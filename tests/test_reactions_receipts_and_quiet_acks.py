"""Message receipts (#2501) and quiet emoji acknowledgments (#1590), provider free."""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import input_status, message_store
from amplifier_web.attention import classify_completion_outcome, quiet_ack_emoji
from amplifier_web.cold_display import ColdRecord
from amplifier_web.management import Management
from amplifier_web.message_interactions import (QUIET_ACK_REACTIONS, REACTIONS, install_routes,
                                                read_annotations)
from amplifier_web.runtime import normalize_event
from amplifier_web.service import AppService


class Runtime:
    def __init__(self):
        self.sent, self.decisions = [], []

    async def start(self, session, emit):
        pass

    async def send(self, session, text, input_id, emit):
        self.sent.append(input_id)

    async def approval(self, *args):
        self.decisions.append(args)

    async def stop(self, identity, *, reason='stopped'):
        pass

    async def close(self):
        pass


class Chat:
    """One root chat driven through the host's real runtime event boundary."""

    def __init__(self, app, sid):
        self.app, self.sid, self.clock = app, sid, 1000.0

    @property
    def session(self):
        return self.app._session(self.sid)

    def at(self):
        self.clock += 1
        return self.clock

    def person(self, exact, text='Thanks!', **extra):
        fields = {'inputOrigin': 'ui', **extra}
        return self.app._message(self.session, 'user', text, fields.pop('via', 'chat'),
                                 inputId=exact, **fields)

    async def event(self, event_name, /, **payload):
        await self.app.on_runtime_event(event_name, {'sessionId': self.sid, 'rootSessionId': self.sid, **payload})

    def steered(self, exact, gen):
        input_status.steering(self.session, {**self.row(exact), 'steering': {
            'generationId': gen, 'disposition': 'applied', 'contextAt': self.at()}})

    async def started(self, exact, gen):
        await self.event('runtime.generation', event='generation.started', generation_id=gen,
                         initial_input_id=exact, observedAt=self.at())

    async def said(self, text, exact, gen):
        await self.event('assistant.message', text=text, inputId=exact, generationId=gen)

    async def finished(self, gen, *inputs, text='Here is the answer.', jobs=(), **extra):
        await self.event('runtime.generation', event='generation.finished', generation_id=gen,
                         input_ids=list(inputs), text=text, active_job_ids=list(jobs),
                         disposition='manager_turn_finished', observedAt=self.at(), **extra)
        await self.settle()

    async def turn(self, exact, reply, *, gen=None, person=True, **extra):
        gen = gen or 'gen-' + exact
        if person:
            self.person(exact)
        await self.started(exact, gen)
        if reply:
            await self.said(reply, exact, gen)
        await self.finished(gen, exact, text=reply, **extra)

    async def settle(self):
        for _ in range(3):
            await asyncio.sleep(0)

    def row(self, exact):
        return next(m for m in self.session['messages'] if m.get('inputId') == exact and m['role'] == 'user')

    def status(self, exact):
        return input_status.annotate(self.session, self.row(exact))['inputStatus']

    def projected(self, exact):
        rows = self.app.session_state(self.sid)['sessions'][0]['messages']
        return next(m for m in rows if m.get('inputId') == exact and m['role'] == 'user')['inputStatus']

    def reactions(self, exact):
        entry = self.session.get('messageAnnotations', {}).get(self.row(exact)['id'], {})
        return entry.get('assistantReactions', [])

    def unread(self):
        return [item for item in self.app.get_state()['attention']['items']
                if item['id'] == 'completion:' + self.sid and not item['read']]

    @property
    def completion_pushes(self):
        return self.app._notify_completion.await_count

    def pushes(self, kind):
        return [call.args[0] for call in self.app._notify_event.await_args_list
                if call.args[0].kind == kind]


@pytest.fixture
async def chat(tmp_path):
    app = AppService(tmp_path / 'data', Runtime(), workspace=tmp_path)
    app.management = Management(app)
    app._notify_completion = AsyncMock()
    app._notify_event = AsyncMock()
    await app.dispatch('session.create', {'title': 'Receipts'})
    try:
        yield Chat(app, app.state['selectedSessionId'])
    finally:
        await app.close()


async def access(chat, mode):
    current = (await chat.app.dispatch('access.get', {'sessionId': chat.sid}))['result']
    await chat.app.dispatch('access.set', {'sessionId': chat.sid, 'scope': 'session', 'mode': mode,
                                           'expectedRevision': current['revision']})


async def ask(chat, exact, gen, **extra):
    result = await chat.app.app_bridge('dispatch', {
        'action': 'question.create',
        'args': {'sessionId': chat.sid, 'prompt': 'Which one?', 'required': True, 'dependency': 'deploy'},
        '_runtimeSessionId': chat.sid, '_generationId': gen,
        '_inputBindings': [{'inputId': exact}], **extra}, chat.sid)
    await chat.settle()
    return result['result']


# --- Receipt version cutover -------------------------------------------------

def lifecycle(kind, exact='input', gen='g', at=10, **extra):
    return {'event': 'generation.' + kind, 'sessionId': 'root', 'rootSessionId': 'root',
            'generation_id': gen, 'observedAt': at,
            **({'initial_input_id': exact} if kind == 'started' else {'input_ids': [exact]}), **extra}


def row(exact='input'):
    return {'id': 'display-' + exact, 'role': 'user', 'inputId': exact, 'text': 'body'}


def plain(session, exact='input'):
    return input_status.annotate(session, row(exact))['inputStatus']


def legacy(exact, phase, basis, **extra):
    return {input_status.PREFIX + exact: {'_closed': True, 'inputStatus': {
        'version': 1, 'inputId': exact, 'phase': phase, 'basis': basis, 'updatedAt': 5, **extra}}}


def test_historical_entries_are_not_relabelled_but_failures_still_report_a_problem():
    session = {'id': 'root', 'messageAnnotations': {
        **legacy('stopped', 'unknown', 'execution_interrupted'),
        **legacy('done', 'done', 'generation_finished'),
        **legacy('decision', 'waiting', 'human_decision'),
        **legacy('failed', 'failed', 'generation_failed', failure={'summary': 'No credit'})}}
    for exact in ('stopped', 'done', 'decision'):
        assert 'receipt' not in plain(session, exact)
    assert plain(session, 'failed')['receipt'] == 'problem'
    assert plain(session, 'failed')['failure'] == {'summary': 'No credit'}
    input_status.generation(session, lifecycle('started'))
    input_status.interrupt(session)
    assert session['messageAnnotations'][input_status.PREFIX + 'input']['receiptVersion'] == 1
    assert plain(session)['receipt'] == 'interrupted'
    assert 'receipt' not in plain(session, 'stopped')


def test_loss_boundary_and_repeated_observations_do_not_upgrade_historical_entries():
    session = {'id': 'root', 'messageAnnotations': legacy('old', 'waiting', 'waiting_workers')}
    session['messageAnnotations'][input_status.PREFIX + 'old']['_closed'] = False
    assert input_status.interrupt(session)
    assert plain(session, 'old')['basis'] == 'execution_interrupted'
    assert 'receipt' not in plain(session, 'old')
    queued = legacy('steer', 'queued', 'steering_queued', generationId='g')
    queued[input_status.PREFIX + 'steer'].update(_closed=False)
    session = {'id': 'root', 'messageAnnotations': queued}
    input_status.steering(session, {**row('steer'), 'steering': {
        'generationId': 'g', 'disposition': 'queued', 'queuedAt': 5}})
    assert 'receiptVersion' not in session['messageAnnotations'][input_status.PREFIX + 'steer']


def test_lifecycle_receipts():
    session = {'id': 'root'}
    input_status.generation(session, lifecycle('started'))
    assert plain(session)['receipt'] == 'working'
    input_status.generation(session, lifecycle('finished', at=20))
    assert plain(session)['receipt'] == 'done'
    assert 'receipt' not in input_status.annotate({'id': 'root'}, row())['inputStatus']
    input_status.generation(session, lifecycle('detached', at=30))
    assert 'receipt' not in plain(session)


# --- Needs input --------------------------------------------------------------

async def test_approval_needs_input_follows_the_actionable_decision(chat):
    chat.person('a'); chat.person('b')
    await chat.started('a', 'g')
    chat.steered('b', 'g')
    await chat.event('approval.requested', id='allow-bash', prompt='Run?', options=['allow', 'deny'],
                     generationId='g', inputIds=['a', 'b', 'job-1'])
    await chat.settle()
    waiting = chat.projected('b')  # The latest human input the generation covers.
    assert waiting['receipt'] == 'needs_input'
    assert waiting['needsInput'] == {'kind': 'approval', 'id': 'allow-bash', 'count': 1}
    assert 'needsInput' not in chat.status('a')
    assert chat.session['approvals'][0]['inputId'] == 'b'
    assert [event.event_id for event in chat.pushes('needs_input')] == ['approval:allow-bash']
    await chat.event('approval.resolved', id='allow-bash', decision='allow')
    cleared = chat.projected('b')
    assert cleared.get('receipt') != 'needs_input' and 'needsInput' not in cleared
    assert cleared['updatedAt'] > waiting['updatedAt']


async def test_answered_approval_advances_the_annotation_time(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.event('approval.requested', id='x', prompt='Run?', options=['allow', 'deny'],
                     generationId='g', inputIds=['a'])
    waiting = chat.projected('a')
    await chat.app.dispatch('approval.respond', {'sessionId': chat.sid, 'id': 'x', 'decision': 'allow'})
    answered = chat.projected('a')
    assert answered['receipt'] == 'working' and answered['updatedAt'] > waiting['updatedAt']


async def test_full_access_auto_settled_approval_never_needs_input(chat):
    await access(chat, 'full')
    chat.person('a')
    await chat.started('a', 'g')
    seen = []
    original = chat.app._publish
    def observe(**kwargs):
        original(**kwargs)
        seen.append(chat.status('a'))
    chat.app._publish = observe
    await chat.event('approval.requested', id='auto', prompt='Run?', options=['allow', 'deny'],
                     generationId='g', inputIds=['a'])
    assert chat.session['approvals'][0]['status'] == 'pending' or chat.session['approvals'][0]['status'] == 'allow'
    for _ in range(20):
        await asyncio.sleep(0)
    assert seen and all(value['receipt'] != 'needs_input' for value in seen)
    assert chat.status('a')['receipt'] == 'working' and not chat.pushes('needs_input')
    await chat.event('approval.requested', id='human', prompt='Sign in', options=['allow', 'deny'],
                     requiresHuman=True, generationId='g', inputIds=['a'])
    assert chat.projected('a')['receipt'] == 'needs_input'
    assert chat.projected('a')['needsInput']['id'] == 'human'


async def test_unbound_or_foreign_decisions_are_never_pinned_to_a_message(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.event('approval.requested', id='unbound', prompt='Run?', options=['allow', 'deny'])
    await chat.event('approval.requested', id='job', prompt='Run?', options=['allow', 'deny'],
                     generationId='job-generation', inputIds=['job-1'])
    await chat.app.dispatch('question.create', {'sessionId': chat.sid, 'prompt': 'Later?',
                                                'required': False, 'dependency': 'later'})
    assert chat.status('a')['receipt'] == 'working'
    assert all('inputId' not in item for item in chat.session['approvals'])
    assert 'sourceInputId' not in chat.session['questions'][0]


async def test_bound_question_survives_completion_and_clears_on_answer(chat):
    chat.person('a', 'Deploy it')
    await chat.started('a', 'g')
    question = await ask(chat, 'a', 'g')
    assert question['sourceInputId'] == 'a' and question['generationId'] == 'g'
    await chat.finished('g', 'a', text='')
    waiting = chat.projected('a')
    assert waiting['receipt'] == 'needs_input'
    assert waiting['needsInput'] == {'kind': 'question', 'id': question['id'], 'count': 1}
    assert not chat.unread() and not chat.completion_pushes  # The question already notified.
    assert [event.kind for event in chat.pushes('needs_input')] == ['needs_input']
    await chat.app.dispatch('question.answer', {'sessionId': chat.sid, 'id': question['id'],
                                                'expectedRevision': 1, 'text': 'The blue one'})
    answered = chat.projected('a')
    assert answered['receipt'] == 'done' and 'needsInput' not in answered
    assert answered['updatedAt'] > waiting['updatedAt']


@pytest.mark.parametrize('action', ['question.cancel', 'question.supersede'])
async def test_cancelled_and_superseded_questions_update_the_receipt(chat, action):
    chat.person('a')
    await chat.started('a', 'g')
    question = await ask(chat, 'a', 'g')
    waiting = chat.projected('a')
    await chat.app.dispatch(action, {'sessionId': chat.sid, 'id': question['id'], 'expectedRevision': 1,
        **({'prompt': 'Which colour?', 'required': True, 'dependency': 'deploy'}
           if action == 'question.supersede' else {})})
    changed = chat.projected('a')
    if action == 'question.cancel':
        assert changed['receipt'] == 'working' and changed['updatedAt'] > waiting['updatedAt']
    else:  # The replacement still asks on behalf of the same turn.
        assert changed['receipt'] == 'needs_input' and changed['needsInput']['id'] != question['id']


async def test_receipt_time_does_not_disturb_lifecycle_ordering(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.event('approval.requested', id='x', prompt='Run?', options=['allow', 'deny'],
                     generationId='g', inputIds=['a'])
    await chat.event('approval.resolved', id='x', decision='allow')
    shown = chat.projected('a')['updatedAt']
    await chat.started('a', 'retry')  # Older clock than the host's receipt stamp.
    assert chat.status('a')['generationId'] == 'retry'
    assert chat.status('a')['updatedAt'] >= shown


def test_worker_approval_carries_its_own_turn_provenance(monkeypatch):
    from amplifier_web import runtime_worker
    emitted = []
    monkeypatch.setattr(runtime_worker, 'publish', emitted.append)

    async def request(worker, host=False):
        token = runtime_worker.HOST_REQUEST.set(host)
        try:
            pending = asyncio.ensure_future(worker.ask('Run?', ['allow', 'deny'], identity='x'))
            await asyncio.sleep(0)
            worker.approvals['x'][0].set_result('allow')
            await pending
        finally:
            runtime_worker.HOST_REQUEST.reset(token)
        return emitted[-2]

    async def scenario():
        worker = runtime_worker.Worker()
        worker.runtime = SimpleNamespace(session_id='root', generation={'id': 'g', 'input_ids': ['a', 'b']})
        asked = await request(worker)
        assert asked['generationId'] == 'g' and asked['inputIds'] == ['a', 'b']
        assert 'inputIds' not in await request(worker, host=True)
        # A background call keeps its assigned turn, never the one running now.
        worker._current_job_call = lambda: 'call'
        worker._job_assignment = lambda call: {'generationId': 'old', 'inputIds': ['first']}
        assert (await request(worker))['inputIds'] == ['first']
        worker._job_assignment = lambda call: None
        assert 'inputIds' not in await request(worker)

    asyncio.run(scenario())


# --- Open historical windows ---------------------------------------------------

def stamps(chat, exact):
    entry = chat.session['messageAnnotations'][input_status.PREFIX + exact]
    return entry['_receiptAt'], chat.session['messageAnnotationRevision']


def advanced(before, after):
    return after[0] > before[0] and after[1] > before[1]


async def annotations(app, sid, identities):
    """The real route handler, as an open historical window calls it."""
    routes = {}

    class App(dict):
        router = SimpleNamespace(add_post=lambda path, handler: routes.__setitem__(path, handler))

    install_routes(App(service=app))
    response = await routes['/api/conversation/annotations'](SimpleNamespace(
        json=AsyncMock(return_value={'sessionId': sid, 'messageIds': identities})))
    return json.loads(response.text)


async def approve(chat, identity, exact='a', gen='g'):
    await chat.event('approval.requested', id=identity, prompt='Run?', options=['allow', 'deny'],
                     generationId=gen, inputIds=[exact])
    await chat.settle()


async def test_resolving_one_of_two_decisions_advances_receipt_and_revision(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await approve(chat, 'x')
    one = stamps(chat, 'a')
    await approve(chat, 'y')  # Only the count moves.
    two = stamps(chat, 'a')
    assert advanced(one, two) and chat.status('a')['needsInput']['count'] == 2
    await chat.event('approval.resolved', id='x', decision='allow')
    left = stamps(chat, 'a')
    assert advanced(two, left)
    assert chat.status('a')['needsInput'] == {'kind': 'approval', 'id': 'y', 'count': 1}
    chat.app._publish()  # An unchanged decision is not news.
    assert stamps(chat, 'a') == left


async def test_replacing_a_pending_decision_advances_receipt_and_revision(chat):
    chat.person('a')
    await chat.started('a', 'g')
    question = await ask(chat, 'a', 'g')
    before = stamps(chat, 'a')
    await chat.app.dispatch('question.supersede', {'sessionId': chat.sid, 'id': question['id'],
        'expectedRevision': 1, 'prompt': 'Which colour?', 'required': True, 'dependency': 'deploy'})
    status = chat.status('a')
    assert status['receipt'] == 'needs_input' and status['needsInput']['id'] != question['id']
    assert status['needsInput']['count'] == 1 and advanced(before, stamps(chat, 'a'))


async def test_annotation_read_returns_freshly_derived_status(chat):
    target = chat.person('a')['id']
    await chat.started('a', 'g')
    await approve(chat, 'x')
    waiting = (await annotations(chat.app, chat.sid, [target]))
    assert waiting['items'][target]['inputStatus']['receipt'] == 'needs_input'
    assert waiting['items'][target]['inputStatus']['needsInput']['id'] == 'x'
    await chat.event('approval.resolved', id='x', decision='allow')
    resolved = await annotations(chat.app, chat.sid, [target])
    status = resolved['items'][target]['inputStatus']
    assert resolved['revision'] > waiting['revision']
    assert status['receipt'] == 'working' and 'needsInput' not in status
    assert status['updatedAt'] > waiting['items'][target]['inputStatus']['updatedAt']
    assert status == chat.projected('a')
    # The window also hears how that turn ended.
    await chat.finished('g', 'a')
    ended = await annotations(chat.app, chat.sid, [target])
    assert ended['revision'] > resolved['revision']
    assert ended['items'][target]['inputStatus']['receipt'] == 'done'
    assert '_receiptWatch' not in chat.session


async def test_annotation_read_returns_quiet_ack_and_nothing_for_unknown_rows(chat):
    await chat.turn('a', '\U0001F44D')
    target = chat.row('a')['id']
    reply = next(m for m in chat.session['messages'] if m['role'] == 'assistant')['id']
    items = (await annotations(chat.app, chat.sid, [target, reply, 'missing']))['items']
    assert items[target]['inputStatus']['quietAck'] == {'emoji': '\U0001F44D', 'messageId': target}
    assert items[reply]['quietAck'] == {'emoji': '\U0001F44D', 'targetMessageId': target}
    assert items['missing'] == {'reactions': [], 'assistantReactions': []}


async def test_cold_annotation_read_keeps_transcript_and_workers_cold(chat):
    target = chat.person('a')['id']
    await chat.started('a', 'g')
    await chat.event('worker.updated', id='job-1', status='running', kind='job')
    await chat.finished('g', 'a', jobs=['job-1'])
    session = chat.session
    message_store.initialize(chat.app.db)
    reference = message_store.sync_messages(chat.app.db, chat.sid, session['messages'])

    class Cold(ColdRecord):
        def __getitem__(self, key):
            assert key not in {'messages', 'workers'}, f'{key} must stay cold'
            return super().__getitem__(key)

    value = {key: row for key, row in dict.items(session) if key not in {'messages', 'workers'}}
    value['_coldFields'] = {'messages': reference, 'workers': {'activeCount': 1}}
    cold = Cold(value, chat.app.db)
    items = read_annotations(cold, [target], db=chat.app.db)['items']
    assert items[target]['inputStatus']['receipt'] == 'background'
    assert input_status.refresh(cold) is False
    cold['_coldFields']['workers'] = {'activeCount': 0}
    assert input_status.refresh(cold) is True
    assert read_annotations(cold, [target], db=chat.app.db)['items'][target]['inputStatus']['receipt'] == 'done'
    assert not dict.__contains__(cold, 'messages') and not dict.__contains__(cold, 'workers')


async def test_annotation_read_resolves_native_history_rows(chat, tmp_path, monkeypatch):
    from amplifier_web import automatic_history
    from amplifier_web.conversation_navigation import source
    root = tmp_path / 'native'
    root.mkdir()
    (root / 'transcript.jsonl').write_text(json.dumps({'role': 'user', 'content': 'Deploy it',
        'metadata': {'amplifier_input': {'version': 1, 'kind': 'user', 'id': 'a'}}}) + '\n')
    monkeypatch.setattr(automatic_history, 'directory', lambda session: root)
    chat.person('a')
    await chat.started('a', 'g')
    await approve(chat, 'x')
    chat.session['messages'] = []  # The window's rows are outside the retained transcript.
    chat.session.update(nativeProject='project', historyManaged=True)
    [(target, *_)], _ = source(chat.session)
    status = (await annotations(chat.app, chat.sid, [target]))['items'][target]['inputStatus']
    assert status['inputId'] == 'a' and status['receipt'] == 'needs_input'


@pytest.mark.parametrize('kind', ['approval', 'question'])
async def test_decision_on_an_unobserved_input_is_delivered_replaced_and_cleared(chat, kind):
    target = chat.person('a')['id']  # No lifecycle observation ever reaches this input.

    async def read():
        result = await annotations(chat.app, chat.sid, [target])
        return result['items'][target].get('inputStatus'), result['revision']

    def stored():
        return (chat.session['messageAnnotations'][input_status.PREFIX + 'a']['_receiptAt'],
                chat.session.get('messageAnnotationRevision', 0))

    assert await read() == (None, 0)
    if kind == 'approval':
        await approve(chat, 'x')
        first = 'x'
    else:
        first = (await ask(chat, 'a', 'g'))['id']
    created, revision = await read()
    before = stored()
    assert revision == before[1] > 0
    assert created['basis'] == 'no_evidence' and created['receipt'] == 'needs_input'
    assert created['needsInput'] == {'kind': kind, 'id': first, 'count': 1}
    assert created == chat.projected('a')

    if kind == 'approval':
        await approve(chat, 'y')  # The count moves, then the ID.
        counted = stored()
        assert advanced(before, counted) and chat.status('a')['needsInput']['count'] == 2
        await chat.event('approval.resolved', id='x', decision='allow')
        before = counted
    else:
        await chat.app.dispatch('question.supersede', {'sessionId': chat.sid, 'id': first,
            'expectedRevision': 1, 'prompt': 'Which colour?', 'required': True, 'dependency': 'deploy'})
    replaced, revision = await read()
    after = stored()
    assert advanced(before, after) and revision == after[1]
    current = replaced['needsInput']['id']
    assert replaced['receipt'] == 'needs_input' and current != first
    assert replaced['updatedAt'] > created['updatedAt']

    if kind == 'approval':
        await chat.event('approval.resolved', id=current, decision='allow')
    else:
        question = chat.session['questions'][-1]
        await chat.app.dispatch('question.answer', {'sessionId': chat.sid, 'id': current,
            'expectedRevision': question['revision'], 'text': 'The blue one'})
    cleared, revision = await read()
    assert advanced(after, stored()) and revision == stored()[1]
    assert cleared['basis'] == 'no_evidence' and cleared['updatedAt'] > replaced['updatedAt']
    assert 'receipt' not in cleared and 'needsInput' not in cleared
    assert cleared == chat.projected('a') and '_receiptWatch' not in chat.session
    settled = stored()
    chat.app._publish()  # Nothing more to say.
    assert stored() == settled


# --- Background work ----------------------------------------------------------

async def test_background_comes_from_live_workers_and_worker_failure_is_not_a_problem(chat):
    chat.person('a', 'Just update me when it is done.')
    await chat.started('a', 'g')
    await chat.event('worker.updated', id='job-1', status='queued', kind='job', name='Delegated work')
    await chat.finished('g', 'a', text='Started.', jobs=['job-1'])
    working = chat.projected('a')
    assert working['receipt'] == 'background'
    entry = chat.session['messageAnnotations'][input_status.PREFIX + 'a']
    assert 'job-1' not in repr(entry) and 'active_job_ids' not in repr(entry)
    await chat.event('worker.updated', id='job-1', status='error', kind='job')
    ended = chat.projected('a')
    assert ended['receipt'] == 'done' and ended['phase'] == 'waiting' and 'failure' not in ended
    assert ended['updatedAt'] > working['updatedAt']
    await chat.event('worker.updated', id='job-2', status='running', kind='job')
    assert chat.projected('a')['receipt'] == 'done'  # Later work is not this turn's.


async def test_private_receipt_bookkeeping_is_not_sent_to_clients(chat):
    await access(chat, 'full')
    chat.person('a')
    await chat.started('a', 'g')
    await chat.event('worker.updated', id='job-1', status='running', kind='job')
    await chat.finished('g', 'a', jobs=['job-1'])
    row = chat.app.session_state(chat.sid)['sessions'][0]
    assert '_receiptWatch' not in row and '_autoSettling' not in row
    assert chat.session['_receiptWatch'] == ['a']


# --- Blank turns --------------------------------------------------------------

async def test_blank_result_is_one_neutral_unread_item_and_no_push(chat):
    await chat.turn('a', '')
    assert chat.status('a')['receipt'] == 'empty' and 'failure' not in chat.status('a')
    [item] = chat.unread()
    assert item['title'] == 'Finished without a reply'
    assert chat.completion_pushes == 0 and not chat.app._notify_event.await_count
    assert chat.session['activity']['label'] == 'Finished without a reply'
    assert chat.session['status'] != 'error' and not chat.session.get('error')
    await chat.finished('gen-a', 'a', text='')  # A duplicate neither pushes nor adds.
    assert len(chat.unread()) == 1 and chat.completion_pushes == 0


@pytest.mark.parametrize('origin', [{'inputOrigin': 'peer', 'via': 'peer'},
                                    {'inputOrigin': 'scheduler', 'via': 'schedule'},
                                    {'inputOrigin': 'agent'}])
async def test_blank_turn_that_no_person_started_announces_nothing(chat, origin):
    chat.person('a', **origin)
    await chat.turn('a', '', person=False)
    assert chat.status('a')['receipt'] == 'done' and not chat.unread() and chat.completion_pushes == 0


async def test_blank_turn_with_delegated_work_outstanding_is_not_empty(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.event('worker.updated', id='job-1', status='running', kind='job')
    await chat.finished('g', 'a', text='', jobs=['job-1'])
    assert chat.status('a')['receipt'] == 'background' and not chat.unread()
    assert chat.completion_pushes == 0


async def test_blank_final_after_written_text_is_a_reply(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.said('Saved. Running one more check.', 'a', 'g')
    await chat.finished('g', 'a', text='')
    assert chat.status('a')['receipt'] == 'done' and len(chat.unread()) == 1
    assert chat.completion_pushes == 1


# --- Quiet acknowledgments ------------------------------------------------------

async def test_written_reply_keeps_unread_and_push(chat):
    await chat.turn('a', 'The build is green.')
    assert chat.status('a')['receipt'] == 'done' and len(chat.unread()) == 1
    assert chat.completion_pushes == 1 and chat.reactions('a') == []


@pytest.mark.parametrize('emoji', QUIET_ACK_REACTIONS)
async def test_single_emoji_reply_becomes_a_quiet_reaction(chat, emoji):
    await chat.turn('a', f'  {emoji}\n')
    status = chat.projected('a')
    target = chat.row('a')['id']
    assert status['receipt'] == 'quiet' and status['quietAck'] == {'emoji': emoji, 'messageId': target}
    assert chat.reactions('a') == [emoji]
    assert read_annotations(chat.session, [target])['items'][target]['assistantReactions'] == [emoji]
    reply = next(m for m in chat.app.session_state(chat.sid)['sessions'][0]['messages']
                 if m['role'] == 'assistant')
    assert reply['quietAck'] == {'emoji': emoji, 'targetMessageId': target}
    assert not chat.unread() and chat.completion_pushes == 0 and not chat.app._notify_event.await_count
    assert chat.session['activity']['label'] == 'Finished quietly'


async def test_heart_without_variation_selector_and_late_saved_reply(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.finished('g', 'a', text='\u2764')
    await chat.said('\u2764', 'a', 'g')
    assert chat.reactions('a') == ['\u2764\ufe0f']
    assert chat.session['messages'][-1]['quietAck']['targetMessageId'] == chat.row('a')['id']
    assert not chat.unread() and chat.completion_pushes == 0


async def test_quiet_ack_never_clears_an_existing_unread_reply(chat):
    await chat.turn('a', 'Full answer.')
    [before] = chat.unread()
    await chat.turn('b', '👍')
    assert chat.unread() == [before] and chat.completion_pushes == 1


async def test_quiet_ack_targets_the_latest_covered_human_input(chat):
    chat.person('a'); chat.person('b')
    await chat.started('a', 'g')
    await chat.finished('g', 'a', 'b', text='🎉')
    assert chat.reactions('a') == [] and chat.reactions('b') == ['🎉']
    assert chat.status('a')['quietAck']['messageId'] == chat.row('b')['id']


async def test_quiet_ack_with_outstanding_work_shows_background_then_quiet(chat):
    chat.person('a', 'Just update me when it is done.')
    await chat.started('a', 'g')
    await chat.event('worker.updated', id='job-1', status='running', kind='job')
    await chat.finished('g', 'a', text='👍', jobs=['job-1'])
    status = chat.projected('a')
    assert status['receipt'] == 'background' and status['quietAck']['emoji'] == '👍'
    assert not chat.unread() and chat.completion_pushes == 0
    await chat.event('worker.updated', id='job-1', status='completed', kind='job')
    assert chat.projected('a')['receipt'] == 'quiet'


@pytest.mark.parametrize('text', ['👍 sounds good', 'Done ✅', '👍👍', '**👍**', '😢', '👍🏽', 'ok'])
async def test_anything_but_one_canonical_emoji_is_a_reply(chat, text):
    await chat.turn('a', text)
    assert chat.status('a')['receipt'] == 'done' and chat.reactions('a') == []
    assert len(chat.unread()) == 1 and chat.completion_pushes == 1


async def test_emoji_after_written_text_is_a_reply(chat):
    chat.person('a')
    await chat.started('a', 'g')
    await chat.said('The key expires tomorrow.', 'a', 'g')
    await chat.said('👍', 'a', 'g')
    await chat.finished('g', 'a', text='👍')
    assert chat.reactions('a') == [] and len(chat.unread()) == 1 and chat.completion_pushes == 1


@pytest.mark.parametrize('origin', [
    {'inputOrigin': 'peer', 'via': 'peer'}, {'inputOrigin': 'agent'},
    {'inputOrigin': 'scheduler', 'via': 'schedule'}, {'inputOrigin': 'voice', 'via': 'call'},
    {'inputOrigin': None},
])
async def test_only_a_persons_typed_turn_can_end_quietly(chat, origin):
    chat.person('a', **origin)
    await chat.turn('a', '👍', person=False)
    assert chat.status('a')['receipt'] == 'done' and chat.reactions('a') == []
    assert len(chat.unread()) == 1 and chat.completion_pushes == 1


@pytest.mark.parametrize('extra', [{'observation_input_id': 'a'}, {'goal_run': True}])
async def test_observation_and_goal_turns_are_not_quiet(chat, extra):
    await chat.turn('a', '👍', **extra)
    assert chat.reactions('a') == [] and len(chat.unread()) == 1


async def test_scheduled_turn_is_not_converted(chat):
    chat.app.schedules.generation = lambda session, payload: True
    await chat.turn('a', '👍')
    assert chat.reactions('a') == [] and chat.completion_pushes == 0 and not chat.unread()


async def test_active_saved_goal_is_not_quiet(chat):
    chat.app.coordination.task = lambda sid: {'status': 'active'}
    await chat.turn('a', '👍')
    assert chat.reactions('a') == [] and len(chat.unread()) == 1


async def test_background_job_report_turn_is_not_quiet(chat):
    chat.person('a')
    await chat.started('job-1', 'g')
    await chat.finished('g', 'job-1', text='👍')
    assert chat.reactions('a') == [] and len(chat.unread()) == 1 and chat.completion_pushes == 1


@pytest.mark.parametrize('child', [{'parentSessionId': 'parent'}, {'sessionKind': 'worker'}])
async def test_child_chat_is_not_quiet_and_keeps_push_suppression(chat, child):
    chat.session.update(child)
    await chat.turn('a', '👍')
    assert chat.reactions('a') == [] and chat.completion_pushes == 0


async def test_replayed_completion_adds_no_reaction_or_push(chat):
    await chat.turn('a', '👍', replay=True)
    assert chat.reactions('a') == [] and chat.completion_pushes == 0


@pytest.mark.parametrize('decision', ['approval', 'unbound-approval', 'question'])
async def test_pending_decision_blocks_quiet_and_is_left_byte_identical(chat, decision):
    chat.person('a')
    await chat.started('a', 'g')
    if decision == 'question':
        await ask(chat, 'a', 'g')
    else:
        await chat.event('approval.requested', id='x', prompt='Run?', options=['allow', 'deny'],
                         **({'generationId': 'g', 'inputIds': ['a']} if decision == 'approval' else {}))
    before = repr((chat.session['approvals'], chat.session.get('questions')))
    await chat.finished('g', 'a', text='👍')
    assert chat.reactions('a') == [] and len(chat.unread()) == 1 and chat.completion_pushes == 1
    assert repr((chat.session['approvals'], chat.session.get('questions'))) == before


async def test_old_unbound_question_does_not_disable_quiet_acks(chat):
    await chat.app.dispatch('question.create', {'sessionId': chat.sid, 'prompt': 'Someday?',
                                                'required': False, 'dependency': 'later'})
    before = copy.deepcopy(chat.session['questions'])
    await chat.turn('a', '👍')
    assert chat.reactions('a') == ['👍'] and chat.session['questions'] == before


async def test_no_reaction_from_any_actor_changes_pending_decisions(chat):
    target = chat.person('a')
    await chat.started('a', 'g')
    await ask(chat, 'a', 'g')
    await chat.event('approval.requested', id='x', prompt='Run?', options=['allow', 'deny'],
                     generationId='g', inputIds=['a'])
    await chat.settle()
    before = repr((chat.session['approvals'], chat.session['questions']))
    for origin in ('ui', 'agent'):
        for emoji in REACTIONS:
            await chat.app.dispatch('message.reaction', {'sessionId': chat.sid, 'messageId': target['id'],
                'emoji': emoji, 'present': True}, origin=origin, caller_session_id=chat.sid)
    assert repr((chat.session['approvals'], chat.session['questions'])) == before
    assert chat.app.runtime.decisions == []
    assert chat.status('a')['receipt'] == 'needs_input'


@pytest.mark.parametrize('status', ['stopping', 'stopped'])
def test_stopped_turn_is_neither_empty_nor_quiet(status):
    session = {'id': 'root', 'status': status, 'messages': [{**row('a'), 'inputOrigin': 'ui'}]}
    event = {'event': 'generation.finished', 'generation_id': 'g', 'input_ids': ['a']}
    assert classify_completion_outcome(session, {**event, 'text': ''})['kind'] == 'silent'
    assert classify_completion_outcome(session, {**event, 'text': '👍'})['kind'] == 'reply'
    session['status'] = 'idle'
    session['failure'] = {'generationId': 'g'}
    assert classify_completion_outcome(session, {**event, 'text': ''})['kind'] == 'silent'
    assert classify_completion_outcome(session, {**event, 'event': 'generation.failed'})['kind'] == 'failed'
    assert quiet_ack_emoji(None) is None


async def test_receipts_survive_restart(chat, tmp_path):
    await chat.turn('a', '👍')
    await chat.turn('b', '')
    chat.app._publish()
    identity, home, workspace = chat.sid, chat.app.data_dir, chat.session['workspace']
    await chat.app.close()
    restored = AppService(home, Runtime(), workspace=Path(workspace))
    try:
        saved = restored._session(identity)
        rows = {m['inputId']: input_status.annotate(saved, m)['inputStatus']
                for m in saved['messages'] if m['role'] == 'user'}
        assert rows['a']['receipt'] == 'quiet' and rows['a']['quietAck']['emoji'] == '👍'
        assert rows['b']['receipt'] == 'empty'
        reply = next(m for m in saved['messages'] if m['role'] == 'assistant')
        assert reply['quietAck']['targetMessageId'] == next(
            m['id'] for m in saved['messages'] if m.get('inputId') == 'a' and m['role'] == 'user')
    finally:
        await restored.close()


def test_goal_turns_are_marked_by_the_worker(monkeypatch):
    from amplifier_web.runtime_worker import Worker
    emitted = []
    monkeypatch.setattr('amplifier_web.runtime_worker.publish', emitted.append)
    worker = Worker()
    worker.runtime = SimpleNamespace(session_id='root', generation={'id': 'g'})
    state = {'goal': {'condition': 'ship it'}}
    worker.session = SimpleNamespace(coordinator=SimpleNamespace(session_state=state, get=lambda name: None))
    worker.observe({'type': 'generation.started', 'generation_id': 'g', 'initial_input_id': 'a'})
    state['goal'] = None  # Completing the goal during this turn does not forget it.
    worker.observe({'type': 'generation.finished', 'generation_id': 'g', 'input_ids': ['a'], 'text': '👍'})
    finished = next(row for row in emitted if row.get('type') == 'generation.finished')
    assert normalize_event(finished, 'root')[1]['goal_run'] is True
