"""Real HTTP protocol bridge; no M365, SSH, paid calls or ACP prompt execution."""
import copy
import asyncio
import json
import time
from pathlib import Path

from aiohttp import ClientSession, web
import pytest

from amplifier_web.external_outbox import outbox_config
from test_automatic_history import app_factory
from test_acp_participant import peer


class VigilWire:
    """Vigil daemon.py wire protocol (schema=1, next_after, {item} transitions)."""
    def __init__(self):
        self.items = {}
        self.calls = []
        self.offline = False
        self.reject_callbacks = False
        self.fail_after_resolve = False

    def emit(self, kind='briefing', **overrides):
        ident = len(self.items) + 1
        item = {'id': ident, 'kind': kind, 'title': f'Notice {ident}', 'body': 'Private source data',
                'options': ['Later', 'Now'] if kind == 'decision' else [],
                'notify': kind != 'fyi', 'untrusted': True, 'state': 'pending',
                'is_digest': False, 'digest_items': None}
        item.update(overrides)
        self.items[ident] = item
        return item

    async def handle(self, request):
        assert request.headers.get('Authorization') == 'Bearer private-outbox-token'
        self.calls.append((request.method, request.path, dict(request.query)))
        if self.offline:
            raise web.HTTPServiceUnavailable()
        if request.path == '/outbox':
            after = int(request.query.get('after', 0))
            items = [item for item in self.items.values() if item['id'] > after
                     and item['state'] in ('pending', 'acked')
                     and (item['kind'] != 'fyi' or request.query.get('include_quiet') == 'true')]
            return web.json_response({'schema': 1, 'items': items[:50],
                                      'next_after': items[-1]['id'] if items else None})
        ident = int(request.match_info['id'])
        item = self.items.get(ident)
        if item is None:
            raise web.HTTPNotFound()
        if request.method == 'POST':
            if self.reject_callbacks:
                raise web.HTTPServiceUnavailable()
            action = request.match_info['action']
            body = await request.json()
            if action == 'resolve':
                assert set(body) == {'choice'}
                assert body['choice'] in item['options']
                if item['state'] == 'resolved':
                    assert item['resolution'] == body
                item.update(state='resolved', resolution=body)
                if self.fail_after_resolve:
                    self.fail_after_resolve = False
                    raise web.HTTPServiceUnavailable()
            else:
                assert body == {}
                if item['state'] == 'pending':
                    item['state'] = 'acked'
                elif item['state'] == 'digested':
                    item['acked_at'] = item.get('acked_at') or time.time()
        return web.json_response({'item': item})


@pytest.fixture
async def bridge(app_factory, tmp_path, aiohttp_server):
    wire = VigilWire()
    http_app = web.Application()
    http_app.router.add_get('/outbox', wire.handle)
    http_app.router.add_get('/outbox/{id}', wire.handle)
    http_app.router.add_post('/outbox/{id}/{action:ack|resolve}', wire.handle)
    server = await aiohttp_server(http_app)
    app = app_factory()
    token = tmp_path / 'outbox-token'
    token.write_text('private-outbox-token')
    token.chmod(0o600)
    agent = {**peer(tmp_path), 'externalOutbox': True, 'externalQuestions': True,
             'outbox': {'enabled': True, 'url': str(server.make_url('')).rstrip('/'),
                        'tokenFile': str(token), 'pollIntervalSeconds': 15}}
    app.server_config = {'externalAgents': [agent]}
    async with ClientSession() as http:
        yield app, wire, app.external_outbox, http, agent


def destination(app):
    sid = app.db.execute('SELECT session_id FROM external_outbox_cursors').fetchone()[0]
    return app._session(sid)


async def test_poll_projection_cursor_answer_ack_and_quiet_provenance(bridge):
    app, wire, poller, http, agent = bridge
    briefing = wire.emit(title='A' * 500)
    decision = wire.emit('decision')
    wire.emit('fyi', notify=False)
    await poller.poll(http, 'fixture')
    session = destination(app)
    assert app.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 3
    assert len(session['ownerOutbox']) == 3
    assert all(row['untrusted'] is True for row in session['ownerOutbox'])
    assert all(message['untrusted'] is True for message in session['messages'])
    attention = app.browser_state()['attention']['items']
    assert any(row['id'].startswith('owner-outbox:') for row in attention)
    assert any(row['id'].startswith('question:') for row in attention)
    assert not any(row.get('messageId') == session['ownerOutbox'][2]['messageId'] for row in attention)
    record = app.questions.store.all(session['id'])[0]
    wire.reject_callbacks = True
    await app.dispatch('question.answer', {'sessionId': session['id'], 'id': record['id'],
        'expectedRevision': record['revision'], 'optionId': '1'}, origin='ui')
    saved = app.questions.store.get(session['id'], record['id'])
    assert saved['answer']['text'] == 'Now' and saved['delivery']['status'] == 'queued'
    assert not app.external_conversations.turns
    notice = next(row for row in attention if row['id'].startswith('owner-outbox:'))
    await app.dispatch('attention.read', {'ids': [notice['id']],
                       'fingerprints': {notice['id']: notice['fingerprint']}}, origin='ui')
    await poller.poll(http, 'fixture')
    assert wire.items[decision['id']]['state'] == 'pending'
    assert app.db.execute('SELECT count(*) FROM external_outbox_callbacks').fetchone()[0] == 2
    wire.reject_callbacks = False
    wire.fail_after_resolve = True
    await poller.poll(http, 'fixture')
    await poller.poll(http, 'fixture')
    assert wire.items[briefing['id']]['state'] == 'acked'
    assert wire.items[decision['id']]['resolution'] == {'choice': 'Now'}
    assert app.questions.store.get(session['id'], record['id'])['delivery']['status'] == 'accepted'
    assert not app.db.execute('SELECT 1 FROM external_outbox_callbacks').fetchone()
    assert 'private-outbox-token' not in json.dumps(app.browser_state())
    assert len(session['messages']) == 3


async def test_rolling_retention_past_35_and_pending_decisions_are_preserved(bridge):
    app, wire, poller, http, _ = bridge
    wire.emit('decision')
    for _ in range(38):
        wire.emit('fyi', notify=False)
    await poller.poll(http, 'fixture')
    session = destination(app)
    assert len(session['ownerOutbox']) == 32
    assert len(session['messages']) == 39
    assert session['ownerOutbox'][0]['kind'] == 'decision'
    assert app.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 39
    await poller.poll(http, 'fixture')
    assert len(session['messages']) == 39


async def test_offline_backoff_recovery_and_restart_cursor_with_durable_callback(bridge, app_factory):
    app, wire, poller, http, agent = bridge
    wire.emit('decision')
    await poller.tick(http)
    session = destination(app)
    question = app.questions.store.all(session['id'])[0]
    await app.dispatch('question.answer', {'sessionId': session['id'], 'id': question['id'],
        'expectedRevision': 1, 'optionId': '0'}, origin='ui')
    home = app.data_dir
    await app.close()
    reopened = app_factory(home=home)
    reopened.server_config = {'externalAgents': [copy.deepcopy(agent)]}
    restored = reopened.external_outbox
    wire.emit('briefing')
    wire.offline = True
    await restored.tick(http)
    assert restored.failures['fixture'] == 1 and restored.due['fixture'] > time.monotonic()
    calls = len(wire.calls)
    await restored.tick(http)
    assert len(wire.calls) == calls  # Real backoff, not a hot retry loop.
    assert reopened.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 1
    wire.offline = False
    restored.due['fixture'] = 0  # Advance the test's scheduling boundary, not the cursor.
    await restored.tick(http)
    assert not restored.failures
    assert wire.items[1]['resolution'] == {'choice': 'Later'}
    assert len(destination(reopened)['messages']) == 2
    assert reopened.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 2


async def test_deferred_digest_expands_exact_original_decision_and_replay_is_idempotent(bridge):
    app, wire, poller, http, _ = bridge
    original = wire.emit('decision', state='digested', notify=False)
    wire.emit('briefing', is_digest=True, digest_items=[{
        'id': original['id'], 'body': 'truncated', 'preview_truncated': True}])
    await poller.poll(http, 'fixture')
    session = destination(app)
    question = app.questions.store.all(session['id'])[0]
    assert question['dependency'] == original['body']
    assert question['options'] == [{'id': '0', 'label': 'Later'}, {'id': '1', 'label': 'Now'}]
    assert question['outboxBridge']['itemId'] == original['id']
    # Simulate a crash after retention and before advancing the page cursor.
    app.db.execute('UPDATE external_outbox_cursors SET cursor=0')
    app.db.commit()
    wire.items[2]['notify'] = False
    await poller.poll(http, 'fixture')
    assert len(session['messages']) == 1
    await app.dispatch('question.answer', {'sessionId': session['id'], 'id': question['id'],
        'expectedRevision': 1, 'optionId': '0'}, origin='ui')
    await poller.poll(http, 'fixture')
    assert wire.items[original['id']]['state'] == 'resolved'
    assert wire.items[2]['state'] == 'acked'  # Complete digest envelope receipt.


@pytest.mark.parametrize('patch', [
    {'url': 'http://remote.example'}, {'url': 'https://a:b@example.org'},
    {'url': 'https://example.org/?token=x'}, {'tokenFile': 'relative'},
    {'enabled': 'yes'}, {'pollIntervalSeconds': True}, {'pollIntervalSeconds': 0}])
def test_outbox_enrollment_validation(patch):
    with pytest.raises(ValueError):
        outbox_config({'enabled': True, 'url': 'http://127.0.0.1:1234', 'tokenFile': '/private/token', **patch})


async def test_revocation_does_not_advance_cursor_or_create_notice(bridge):
    app, wire, poller, http, agent = bridge
    wire.emit()
    agent['externalOutbox'] = False
    await poller.tick(http)
    assert not app.db.execute('SELECT 1 FROM external_outbox_cursors').fetchone()
    assert not wire.calls


async def test_exact_32_unresolved_decisions_refuse_but_resume_after_answer(bridge):
    app, wire, poller, http, _ = bridge
    for _ in range(33):
        wire.emit('decision')
    with pytest.raises(ValueError, match='decision'):
        await poller.poll(http, 'fixture')
    session = destination(app)
    assert len(session['ownerOutbox']) == 32
    assert app.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 32
    question = app.questions.store.all(session['id'])[0]
    await app.dispatch('question.answer', {'sessionId': session['id'], 'id': question['id'],
        'expectedRevision': 1, 'optionId': '0'}, origin='ui')
    await poller.poll(http, 'fixture')
    assert len(session['ownerOutbox']) == 32
    assert app.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 33


async def test_real_vigil_daemon_routes_and_store_to_real_poller(
        app_factory, tmp_path, aiohttp_server, monkeypatch):
    """Cross-repo contract certification when testing this workspace checkout.

    Standalone Unified still runs the independent exact-wire tests above.
    """
    source = Path(__file__).resolve().parents[3] / 'amplifier-constellation-vigil' / 'src'
    if not source.is_dir():
        pytest.skip('Sibling Vigil checkout is needed for cross-repository certification.')
    monkeypatch.syspath_prepend(str(source))
    from vigil.config import Config, ensure_layout
    from vigil.daemon import Daemon
    home = tmp_path / 'vigil'
    ensure_layout(home)
    config = Config(home, {'agent': {'timezone': 'UTC'}})
    config.write_secret('outbox-token', 'private-outbox-token')
    daemon = Daemon(config)
    try:
        briefing = daemon.outbox.emit('briefing', 'Real briefing', 'mail source', untrusted=True)
        decision = daemon.outbox.emit('decision', 'Real decision', 'draft only',
                                     options=['Later', 'Now'], exception=True, untrusted=True)
        daemon.outbox.emit('fyi', 'Quiet', 'silent source', untrusted=True)
        daemon.store.run("UPDATE outbox SET state='pending',available_at=0,exception=1 WHERE id=?", (briefing,))
        http_app = web.Application()
        http_app.add_routes(daemon.proactive_routes())
        server = await aiohttp_server(http_app)
        app = app_factory()
        app.server_config = {'externalAgents': [{
            **peer(tmp_path), 'externalOutbox': True, 'externalQuestions': True,
            'outbox': {'enabled': True, 'url': str(server.make_url('')).rstrip('/'),
                       'tokenFile': str(home / 'secrets/outbox-token')}}]}
        async with ClientSession() as http:
            await app.external_outbox.poll(http, 'fixture')
            session = destination(app)
            assert len(session['messages']) == 3
            assert session['ownerOutbox'][-1]['notify'] is False
            question = app.questions.store.all(session['id'])[0]
            await app.dispatch('question.answer', {'sessionId': session['id'], 'id': question['id'],
                'expectedRevision': 1, 'optionId': '1'}, origin='ui')
            notice = next(row for row in app.browser_state()['attention']['items']
                          if row['id'].startswith('owner-outbox:'))
            await app.dispatch('attention.read', {'ids': [notice['id']],
                               'fingerprints': {notice['id']: notice['fingerprint']}}, origin='ui')
            await app.external_outbox.poll(http, 'fixture')
            assert daemon.outbox.get(decision)['resolution'] == {'choice': 'Now'}
            assert daemon.outbox.get(briefing)['state'] == 'acked'
            assert not app.db.execute('SELECT 1 FROM external_outbox_callbacks').fetchone()
    finally:
        daemon.store.close()


async def test_quiet_decision_stays_available_without_attention_and_poller_closes(bridge):
    app, wire, poller, http, _ = bridge
    wire.emit('decision', notify=False)
    await poller.tick(http)
    session = destination(app)
    assert app.questions.store.all(session['id'])[0]['notify'] is False
    assert not [row for row in app.browser_state()['attention']['items']
                if row['id'].startswith(('owner-outbox:', 'question:'))]
    poller.start()
    task = poller.task
    poller.start()
    assert poller.task is task
    await asyncio.sleep(0)
    await poller.close()
    assert task.done() and poller.task is None


async def test_private_token_permissions_fail_closed_then_recover(bridge):
    app, wire, poller, http, agent = bridge
    wire.emit()
    token = Path(agent['outbox']['tokenFile'])
    token.chmod(0o644)
    await poller.tick(http)
    assert not wire.calls and poller.failures['fixture'] == 1
    token.chmod(0o600)
    poller.due['fixture'] = 0
    await poller.tick(http)
    assert len(destination(app)['messages']) == 1


async def test_empty_poll_does_not_republish_and_invalid_decision_is_not_retained(bridge):
    app, wire, poller, http, _ = bridge
    await poller.poll(http, 'fixture')
    revision = app.state['revision']
    await poller.poll(http, 'fixture')
    assert app.state['revision'] == revision
    wire.emit('decision', options=[])
    with pytest.raises(ValueError, match='options'):
        await poller.poll(http, 'fixture')
    assert not destination(app)['messages']
    assert app.db.execute('SELECT cursor FROM external_outbox_cursors').fetchone()[0] == 0
