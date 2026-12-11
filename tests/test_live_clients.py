import asyncio
import json

import pytest

from amplifier_web.server import create_app
from amplifier_web.service import AppService, AppError
from test_service import Runtime


@pytest.fixture
async def live(tmp_path):
    service = AppService(tmp_path / "app", Runtime(), workspace=tmp_path)
    await service.dispatch("session.create", {"title": "First"})
    first = service.state["selectedSessionId"]
    await service.dispatch("session.create", {"title": "Second"})
    second = service.state["selectedSessionId"]
    for client in ("browser-a", "browser-b"):
        service.clients.attach(client)
    yield service, first, second
    await service.close()


async def command(service, client, action, args=None, **kwargs):
    with service.clients.bind(client):
        return await service.dispatch(action, args, **kwargs)


def snapshot(service, client):
    with service.clients.bind(client):
        return service.browser_state()


@pytest.mark.parametrize('requested_resume,existing_target,expected', [
    ('prior', False, 'prior'),
    ('missing', False, None),
    (None, False, None),
    ('prior', True, None),
])
async def test_attach_reports_only_an_actual_prior_view_copy(
        authenticated_client, tmp_path, requested_resume, existing_target, expected):
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    service = app['service']
    service.clients.attach('prior')
    with service.clients.bind('prior'):
        service.clients.draft(None, 'Private prior view')
    service.clients.records['prior']['questionAttachmentClientId'] = 'private-custodian'
    if existing_target:
        service.clients.attach('current')
    client = await authenticated_client(app)
    payload = {'clientId': 'current', 'includeState': False}
    if requested_resume is not None:
        payload['resumeClientId'] = requested_resume
    response = await client.post('/api/clients/attach', json=payload)
    assert response.status == 200, await response.text()
    result = await response.json()
    assert result['resumedClientId'] == expected
    assert result['clientId'] == 'current'
    assert result['hostInstanceId'] == service.instance_id
    assert 'private-custodian' not in json.dumps(result)
    assert 'Private prior view' not in json.dumps(result)
    assert service.clients.records['current']['view'].get('draft', '') == (
        'Private prior view' if expected else '')
    repeated = await client.post('/api/clients/attach', json=payload)
    assert repeated.status == 200
    assert (await repeated.json())['resumedClientId'] is None


@pytest.mark.parametrize('scope', [None, 'a' * 64])
async def test_attach_does_not_report_resume_without_authentication(aiohttp_client, tmp_path, scope):
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    app['service'].clients.attach('prior')
    client = await aiohttp_client(app)
    response = await client.post('/api/clients/attach', json={
        'clientId': 'current', 'resumeClientId': 'prior', 'includeState': False,
        **({'resumeHistoryScope': scope} if scope is not None else {})})
    assert response.status in {401, 403}
    assert 'resumedClientId' not in await response.text()
    assert 'current' not in app['service'].clients.records


@pytest.mark.parametrize('matching,existing_target', [(True, False), (False, False),
                                                     (True, True), (False, True)])
async def test_persistent_view_checks_authenticated_scope_before_copying(
        authenticated_client, tmp_path, matching, existing_target):
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    service = app['service']
    client = await authenticated_client(app)
    response = await client.post('/api/clients/attach', json={
        'clientId': 'prior', 'includeState': False})
    assert response.status == 200
    scope = (await response.json())['historyScope']
    with service.clients.bind('prior'):
        service.clients.draft(None, 'Private retained input')
    service.clients.records['prior']['questionAttachmentClientId'] = 'private-custodian'
    if existing_target:
        service.clients.attach('current')
        with service.clients.bind('current'):
            service.clients.draft(None, 'Existing current input')
    response = await client.post('/api/clients/attach', json={
        'clientId': 'current', 'resumeClientId': 'prior', 'includeState': False,
        'resumeHistoryScope': scope if matching else ('a' if scope[0] != 'a' else 'b') + scope[1:]})
    assert response.status == 200, await response.text()
    result = await response.json()
    copied = matching and not existing_target
    assert result['resumedClientId'] == ('prior' if copied else None)
    assert result['historyScope'] == scope
    current = service.clients.records['current']
    assert current['view']['draft'] == ('Existing current input' if existing_target else
                                       'Private retained input' if copied else '')
    assert current.get('questionAttachmentClientId') == ('private-custodian' if copied else None)
    assert service.clients.records['prior']['view']['draft'] == 'Private retained input'
    assert 'Private retained input' not in json.dumps(result)
    assert 'private-custodian' not in json.dumps(result)
    assert not service.runtime.sent and not service.runtime.started


@pytest.mark.parametrize('scope,resume', [(None, 'prior'), ('', 'prior'), ('a' * 63, 'prior'),
                                       ('A' * 64, 'prior'), (42, 'prior'),
                                       ('a' * 64, None), ('a' * 64, '')])
async def test_persistent_view_refuses_invalid_scope_before_attaching(
        authenticated_client, tmp_path, scope, resume):
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    service = app['service']
    service.clients.attach('prior')
    client = await authenticated_client(app)
    response = await client.post('/api/clients/attach', json={
        'clientId': 'current', 'resumeClientId': resume, 'resumeHistoryScope': scope,
        'includeState': False})
    assert response.status == 400, await response.text()
    assert 'current' not in service.clients.records


async def test_attach_acknowledges_immediate_predecessor_across_reload_and_host_restart(
        authenticated_client, tmp_path):
    home = tmp_path / 'app'
    app = await create_app(home, preload_providers=False, workspace=tmp_path,
                           runtime=Runtime(), voice=False, background_updates=False)
    service = app['service']
    client = await authenticated_client(app)

    async def attach(transport, identity, resume=None):
        payload = {'clientId': identity, 'protocolVersion': 1, 'includeState': False}
        if resume is not None:
            payload['resumeClientId'] = resume
        response = await transport.post('/api/clients/attach', json=payload)
        assert response.status == 200, await response.text()
        return await response.json()

    assert (await attach(client, 'tab-a'))['resumedClientId'] is None
    with service.clients.bind('tab-a'):
        service.clients.draft(None, 'Private draft survives reload')
    service._save_changes()
    first = await attach(client, 'tab-b', 'tab-a')
    assert first['resumedClientId'] == 'tab-a'
    assert service.clients.records['tab-b']['questionAttachmentClientId'] == 'tab-a'
    second = await attach(client, 'tab-c', 'tab-b')
    assert second['resumedClientId'] == 'tab-b'
    assert service.clients.records['tab-c']['questionAttachmentClientId'] == 'tab-a'
    assert service.clients.records['tab-a']['drafts'][''] == 'Private draft survives reload'
    assert all('questionAttachmentClientId' not in result for result in (first, second))
    assert not service.runtime.sent and not service.runtime.started
    await client.close()

    restarted = await create_app(home, preload_providers=False, workspace=tmp_path,
                                 runtime=Runtime(), voice=False, background_updates=False)
    transport = await authenticated_client(restarted)
    restored = await attach(transport, 'tab-d', 'tab-c')
    record = restarted['service'].clients.records['tab-d']
    assert restored['resumedClientId'] == 'tab-c'
    assert record['questionAttachmentClientId'] == 'tab-a'
    assert record['drafts'][''] == 'Private draft survives reload'
    assert not restarted['service'].runtime.sent and not restarted['service'].runtime.started
    assert (await attach(transport, 'fresh-tab'))['resumedClientId'] is None
    assert 'questionAttachmentClientId' not in restarted['service'].clients.records['fresh-tab']


@pytest.mark.parametrize('pinned', [False, True])
async def test_new_web_document_retains_canvas_controls(live, pinned):
    service, first, _ = live
    await command(service, 'browser-a', 'view.update', {'patch': {
        'canvasControlsExpanded': True, 'canvasControlsPinned': pinned, 'draft': 'Keep draft'}})
    # A transport reattachment is not a page reload.
    service.clients.attach('browser-a')
    assert snapshot(service, 'browser-a')['view']['canvasControlsExpanded']
    service.clients.attach('reloaded-web', resume='browser-a')
    state = snapshot(service, 'reloaded-web')
    assert state['view']['canvasControlsExpanded'] is True
    assert state['view']['draft'] == 'Keep draft'
    assert snapshot(service, 'browser-a')['view']['canvasControlsExpanded']
    service.clients.attach('resumed-api', resume='browser-a', kind='api')
    assert snapshot(service, 'resumed-api')['view']['canvasControlsExpanded']


async def test_reconcile_observes_unsaved_catalog_changes_without_losing_other_client_state(live):
    from copy import deepcopy
    service, first, second = live
    a, b = (service.clients.records[name] for name in ('browser-a', 'browser-b'))
    a.update(selectedSessionId=first, canvas={'id': 'canvas-a', 'kind': 'markdown', 'content': 'Private canvas'})
    a['drafts'].update({first: 'Private first draft', '': 'Pre-chat draft'})
    b.update(selectedSessionId=second, canvas={'id': 'canvas-b', 'kind': 'markdown', 'content': 'Other canvas'})
    b['drafts'][second] = 'Other draft'
    service.clients.reconcile('browser-a')
    service.clients.reconcile('browser-b')
    before_b, revision = deepcopy(b), service.state['revision']
    original = service._session(first)
    # Membership must stay fresh before any save/revision, even when length and
    # list identity remain unchanged. Reordering must not change selection.
    service._state['sessions'].reverse()
    service.clients.reconcile('browser-a')
    assert a['selectedSessionId'] == first and a['canvas']['content'] == 'Private canvas'
    index = service._state['sessions'].index(original)
    service._state['sessions'][index] = {**original, 'id': 'replacement'}
    service.directory.sync([], service._state, deleted=[first])  # Explicit membership removal, not eviction.
    service.clients.reconcile('browser-a')
    assert a['selectedSessionId'] is None and a['canvas'] == {}
    assert a['view']['draft'] == 'Pre-chat draft'
    assert a['drafts'][first] == 'Private first draft'
    assert b == before_b
    service._state['sessions'][index] = original
    a['selectedSessionId'] = first
    service.clients.reconcile('browser-a')
    assert a['selectedSessionId'] == first and a['view']['draft'] == 'Private first draft'
    assert service.state['revision'] == revision


async def test_reconcile_refreshes_workspace_fallback_and_restores_retained_canvas(live):
    from amplifier_web.resource_files import put
    service, first, _ = live
    record = service.clients.records['browser-a']
    fallback = service._state['selectedWorkspaceId']
    extra = {**service._state['workspaces'][0], 'id': 'temporary-workspace'}
    service._state['workspaces'].append(extra)
    record.update(selectedSessionId=first, selectedWorkspaceId=extra['id'],
        canvas={'id': 'retained', 'kind': 'markdown', 'contentResource': put(service.db, {'content': 'Retained source'})})
    record['drafts'][first] = 'Unsent'
    service.clients.reconcile('browser-a')
    assert record['selectedWorkspaceId'] == extra['id']
    assert record['canvas']['content'] == 'Retained source'
    assert 'contentResource' not in record['canvas']
    service._state['workspaces'][-1] = {**extra, 'id': 'replacement-workspace'}
    service.clients.reconcile('browser-a')
    assert record['selectedWorkspaceId'] == fallback
    assert record['selectedSessionId'] == first and record['view']['draft'] == 'Unsent'
    assert record['canvas']['content'] == 'Retained source'
    service._state['workspaces'].pop()


async def test_reconcile_stops_after_finding_each_selected_identity(live):
    service, first, _ = live
    class ObservedRow(dict):
        reads = 0
        def __getitem__(self, key):
            if key == 'id':
                self.reads += 1
            return super().__getitem__(key)
    record = service.clients.records['browser-a']
    record['selectedSessionId'] = first
    sessions, workspaces = service._state['sessions'], service._state['workspaces']
    unused_session, unused_workspace = ObservedRow(id='unused-session'), ObservedRow(id='unused-workspace')
    service._state['sessions'] = [service._session(first), unused_session]
    service._state['workspaces'] = [workspaces[0], unused_workspace]
    try:
        service.clients.reconcile('browser-a')
        assert unused_session.reads == unused_workspace.reads == 0
    finally:
        service._state.update(sessions=sessions, workspaces=workspaces)


async def test_restart_keeps_private_native_selection_until_catalog_is_loaded(tmp_path, monkeypatch):
    from test_automatic_history import native_session, ObservedRuntime
    native_session(tmp_path / 'native-project', 'saved-private')
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    await service.history.refresh()
    selected = service._session('saved-private')
    record = service.clients.attach('private-browser')
    record.update(selectedSessionId=selected['id'], selectedWorkspaceId=selected['workspaceId'])
    record['drafts'][selected['id']] = 'Retained native draft'
    service.clients.dirty.add('private-browser')
    service._publish()
    await service.close()
    restarted = AppService(tmp_path / 'app', ObservedRuntime(), workspace=tmp_path)
    try:
        assert restarted.state['sharedHistory']['loading']
        restored = restarted.clients.attach('private-browser')
        assert restored['selectedSessionId'] == selected['id']
        assert restored['selectedWorkspaceId'] == selected['workspaceId']
        assert restored['view']['draft'] == 'Retained native draft'
        await restarted.history.refresh(force=False)
        restarted.clients.reconcile('private-browser')
        assert restored['selectedSessionId'] == selected['id']
        assert restored['view']['draft'] == 'Retained native draft'
        assert not restarted.runtime.started and not restarted.runtime.sent
    finally:
        await restarted.close()


@pytest.mark.parametrize('outcome', ['rediscovered', 'complete-absent', 'navigate', 'deleted'])
@pytest.mark.parametrize('slice_budget', [None, 1])
async def test_cache_recovery_preserves_private_selection_across_partial_passes(
        tmp_path, monkeypatch, outcome, slice_budget):
    from test_automatic_history import native_session, ObservedRuntime
    native_session(tmp_path/'native-project', 'saved-recovery')
    def create(runtime):
        app = AppService(tmp_path/'app', runtime, workspace=tmp_path)
        if slice_budget is not None:
            app.history.index._recovery_budget = slice_budget
            monkeypatch.setattr(app.history.index, '_invalidations', lambda: (False, set()))
        return app

    async def discover(app, *, force=True):
        # Explicit refresh still advances bounded discovery. Establish the
        # known fixture row without assuming one slice completes the catalog.
        for _ in range(64):
            await app.history.refresh(force=force)
            row = app.directory.resolve('saved-recovery')
            if row is not None:
                return row
        pytest.fail('Saved recovery fixture was not discovered after 64 bounded passes')

    service = create(Runtime())
    await service.dispatch('session.create', {'title':'Other current chat'})
    current = service.state['selectedSessionId']
    selected = await discover(service)
    record = service.clients.attach('private-browser')
    record.update(selectedSessionId=selected['id'], selectedWorkspaceId=selected['workspaceId'],
                  canvas={'id':'retained-canvas', 'kind':'markdown', 'content':'Saved preview', 'open':True})
    record['drafts'][selected['id']] = 'Keep the private draft'
    service.clients.dirty.add('private-browser')
    service._publish()
    await service.close()
    # Simulate loss of the disposable native cache, not canonical history or
    # saved client state. The selected owner has no local presentation record.
    for suffix in ('', '-wal', '-shm'):
        (tmp_path/'app'/('native-catalog.sqlite3'+suffix)).unlink(missing_ok=True)
    restarted = create(ObservedRuntime())
    try:
        restored = restarted.clients.attach('private-browser')
        assert restarted.directory.resolve(selected['id']) is None
        for phase, issues in (('running', []), ('unavailable', []),
                              ('complete', [{'reason':'A project could not be read'}]), ('running', [])):
            restarted.state['sharedHistory'].update(loading=False, reconciliation={'phase':phase},
                                                    issues=issues, issueCount=len(issues))
            restarted.clients.reconcile('private-browser')
            assert restored['selectedSessionId'] == selected['id']
            assert restored['selectedWorkspaceId'] == selected['workspaceId']
            assert restored['view']['draft'] == 'Keep the private draft'
            assert restored['canvas']['content'] == 'Saved preview'
            assert selected['id'] not in {row['id'] for row in restarted.state['sessions']}
        if outcome == 'rediscovered':
            await discover(restarted, force=False)
            restarted.clients.reconcile('private-browser')
            assert restarted.directory.resolve(selected['id']) is not None
            assert restored['selectedSessionId'] == selected['id']
            assert restored['canvas']['content'] == 'Saved preview'
        elif outcome == 'navigate':
            await command(restarted, 'private-browser', 'session.select', {'id':current})
            assert restored['selectedSessionId'] == current
            await discover(restarted, force=False)
            restarted.clients.reconcile('private-browser')
            assert restored['selectedSessionId'] == current
        else:
            if outcome == 'deleted':
                restarted.forget_session_records([selected['id']])
            else:
                restarted.state['sharedHistory'].update(loading=False, reconciliation={'phase':'complete'})
            restarted.clients.reconcile('private-browser')
            assert restored['selectedSessionId'] is None and restored['canvas'] == {}
        assert 'private-browser' not in restarted.clients.startup_selections
        assert restored['drafts'][selected['id']] == 'Keep the private draft'
        assert not restarted.runtime.started and not restarted.runtime.sent
    finally:
        await restarted.close()


async def test_pre_conversation_drafts_are_private_and_survive_reload_and_restart(tmp_path):
    service = AppService(tmp_path / "app", Runtime(), workspace=tmp_path)
    for identity in ("browser-a", "browser-b"):
        service.clients.attach(identity)
    for identity, draft in (("browser-a", "Private first draft"), ("browser-b", "Other draft")):
        await command(service, identity, "view.update", {"sessionId": None, "patch": {"draft": draft}})
    assert snapshot(service, "browser-a")["sessions"] == []
    assert snapshot(service, "browser-a")["view"]["draft"] == "Private first draft"
    assert snapshot(service, "browser-b")["view"]["draft"] == "Other draft"
    service.clients.attach("reloaded", resume="browser-a")
    assert snapshot(service, "reloaded")["view"]["draft"] == "Private first draft"
    await service.close()
    restored = AppService(tmp_path / "app", Runtime(), workspace=tmp_path)
    try:
        assert snapshot(restored, "reloaded")["view"]["draft"] == "Private first draft"
        assert snapshot(restored, "browser-b")["view"]["draft"] == "Other draft"
        await command(restored, "reloaded", "session.create", {})
        selected = snapshot(restored, "reloaded")
        sid = selected["selectedSessionId"]
        assert selected["view"]["draft"] == "Private first draft"
        assert restored.clients.records["reloaded"]["drafts"].get("", "") == ""
        # A delayed empty-composer autosave must not overwrite the new chat.
        await command(restored, "reloaded", "view.update", {"sessionId": None, "patch": {"draft": "Late empty draft"}})
        assert snapshot(restored, "reloaded")["view"]["draft"] == "Private first draft"
        assert restored.clients.records["reloaded"]["drafts"][sid] == "Private first draft"
        assert snapshot(restored, "browser-b")["selectedSessionId"] is None
        assert snapshot(restored, "browser-b")["view"]["draft"] == "Other draft"
        assert restored.runtime.sent == []
    finally:
        await restored.close()


async def test_views_drafts_selection_and_device_effects_are_independent(live):
    service, first, second = live
    await command(service, "browser-a", "session.select", {"id": first})
    await command(service, "browser-a", "view.update", {"patch": {"draft": "Private A", "panel": "settings", "navWidth": 380}})
    await command(service, "browser-b", "view.update", {"patch": {"draft": "Private B", "panel": "appearance"}})
    a, b = snapshot(service, "browser-a"), snapshot(service, "browser-b")
    assert a["selectedSessionId"] == first and b["selectedSessionId"] == second
    assert a["view"]["draft"] == "Private A" and b["view"]["draft"] == "Private B"
    assert a["view"]["panel"] == "settings" and b["view"]["panel"] == "appearance"
    assert "Private A" not in json.dumps(b) and "Private B" not in json.dumps(a)
    await command(service, "browser-a", "session.select", {"id": second})
    assert snapshot(service, "browser-a")["view"]["draft"] == ""
    assert service._session(first).get("draft", "") == ""
    # A delayed save belongs to its original conversation, not current selection.
    await command(service, "browser-a", "view.update", {"sessionId": first, "patch": {"draft": "Later A"}})
    assert snapshot(service, "browser-a")["view"]["draft"] == ""
    await command(service, "browser-a", "session.select", {"id": first})
    assert snapshot(service, "browser-a")["view"]["draft"] == "Later A"
    await command(service, "browser-a", "notification.request")
    assert snapshot(service, "browser-a")["deviceCommands"][-1]["clientId"] == "browser-a"
    assert snapshot(service, "browser-b")["deviceCommands"] == []


async def test_both_clients_receive_shared_progress_with_their_own_view(live):
    service, first, _ = live
    for client in ("browser-a", "browser-b"):
        await command(service, client, "session.select", {"id": first})
    with service.clients.bind("browser-a"):
        a = service.subscribe()
    with service.clients.bind("browser-b"):
        b = service.subscribe()
    try:
        await command(service, "browser-a", "view.update", {"patch": {"draft": "A's next message"}})
        await command(service, "browser-b", "conversation.send", {"sessionId": first, "text": "Shared input"}, command_id="send-once")
        await command(service, "browser-b", "conversation.send", {"sessionId": first, "text": "Shared input"}, command_id="send-once")
        assert len(service.runtime.sent) == 1
        await service.on_runtime_event("assistant.delta", {"sessionId": first, "text": "Partial response"})
        await service._flush_pending_progress()
        for queue, client in ((a, "browser-a"), (b, "browser-b")):
            while not queue.empty():
                latest = queue.get_nowait()
            session = next(s for s in latest["sessions"] if s["id"] == first)
            assert session["streaming"] == "Partial response"
            assert sum(m["text"] == "Shared input" for m in session["messages"]) == 1
            assert latest["client"]["id"] == client
        assert snapshot(service, "browser-a")["view"]["draft"] == "A's next message"
    finally:
        service.unsubscribe(a)
        service.unsubscribe(b)
    assert service.runtime.stopped == []


async def test_explicit_stop_does_not_follow_another_client_selection(live):
    service, first, second = live
    await command(service, "browser-a", "session.select", {"id": second})
    await command(service, "browser-b", "session.select", {"id": first})
    await command(service, "browser-a", "conversation.stop", {"sessionId": first})
    await asyncio.gather(*service.tasks)
    assert service.runtime.stopped == [first]
    assert snapshot(service, "browser-a")["selectedSessionId"] == second


async def test_reload_and_duplicate_tab_clone_presentation_without_sharing_it(live):
    service, first, _ = live
    await command(service, "browser-a", "session.select", {"id": first})
    await command(service, "browser-a", "view.update", {"patch": {"draft": "Saved draft"}})
    service.clients.attach("reloaded", resume="browser-a")
    service.clients.attach("duplicated", resume="browser-a")
    assert snapshot(service, "reloaded")["view"]["draft"] == "Saved draft"
    await command(service, "duplicated", "view.update", {"patch": {"draft": "Independent"}})
    assert snapshot(service, "reloaded")["view"]["draft"] == "Saved draft"
    assert snapshot(service, "browser-a")["view"]["draft"] == "Saved draft"


async def test_client_draft_and_command_receipt_survive_host_restart(tmp_path):
    service = AppService(tmp_path / "app", Runtime(), workspace=tmp_path)
    await service.dispatch("session.create", {})
    first = service.state["selectedSessionId"]
    service.clients.attach("terminal", kind="tui")
    await command(service, "terminal", "conversation.send", {"sessionId": first, "text": "Once"}, command_id="durable-input")
    await command(service, "terminal", "view.update", {"patch": {"draft": "Keep for later"}})
    instance = service.instance_id
    await service.close()
    restored = AppService(tmp_path / "app", Runtime(), workspace=tmp_path)
    try:
        result = await command(restored, "terminal", "conversation.send", {"sessionId": first, "text": "Once"}, command_id="durable-input")
        assert result["duplicate"] and restored.runtime.sent == []
        assert snapshot(restored, "terminal")["view"]["draft"] == "Keep for later"
        assert restored.instance_id != instance
    finally:
        await restored.close()


async def read_event(response):
    while True:
        line = await asyncio.wait_for(response.content.readline(), 2)
        if line.startswith(b"data: "):
            return json.loads(line[6:])


async def test_http_session_contract_sse_reconnect_and_command_target(authenticated_client, tmp_path):
    runtime = Runtime()
    app = await create_app(tmp_path / "app", workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    service = app["service"]
    await service.dispatch("session.create", {})
    sid = service.state["selectedSessionId"]
    response = await client.post("/api/clients/attach", json={"clientId": "tui", "kind": "tui", "protocolVersion": 1})
    assert response.status == 200
    headers = {"X-Amplifier-Client": "tui"}
    endpoint = f"/api/sessions/{sid}"
    stream = await client.get(endpoint + "/events?clientId=tui")
    initial = await read_event(stream)
    stream.close()
    assert initial["session"]["id"] == sid
    payload = {"id": "one-input", "action": "conversation.send", "args": {"text": "While detached"}}
    response = await client.post(endpoint + "/commands", json=payload, headers=headers)
    assert response.status == 200
    response = await client.post(endpoint + "/commands", json=payload, headers=headers)
    assert (await response.json())["duplicate"]
    assert len(runtime.sent) == 1 and runtime.stopped == []
    stream = await client.get(endpoint + "/events?clientId=tui", headers={"Last-Event-ID": "old-instance:0"})
    latest = await read_event(stream)
    stream.close()
    assert any(m["text"] == "While detached" for m in latest["session"]["messages"])
    response = await client.post(endpoint + "/commands", json={**payload, "id": "bad-target", "args": {"text": "Wrong", "sessionId": "elsewhere"}}, headers=headers)
    assert response.status == 400 and len(runtime.sent) == 1
    response = await client.post(endpoint + "/commands", json={"action": "conversation.send", "args": {"text": "Missing ID"}}, headers=headers)
    assert response.status == 400


async def test_client_state_is_not_an_authentication_bypass(authenticated_client, tmp_path):
    app = await create_app(tmp_path / "app", workspace=tmp_path, runtime=Runtime(),
                           voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    client.session.headers.pop("Authorization")
    response = await client.post("/api/clients/attach", json={"clientId": "not-authenticated"})
    assert response.status in {401, 403}
    assert "not-authenticated" not in app["service"].clients.records


async def test_session_commands_share_assignment_authority_and_retry_identity(authenticated_client, tmp_path):
    app = await create_app(tmp_path/'app', workspace=tmp_path, runtime=Runtime(),
                           voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Owner'})
    sid = service._session()['id']
    await service.dispatch('session.create', {'title': 'Independent'})
    selected = service._session()['id']
    await client.post('/api/clients/attach', json={'clientId': 'assignment-terminal', 'kind': 'tui'})
    headers = {'X-Amplifier-Client': 'assignment-terminal'}
    endpoint = f'/api/sessions/{sid}/commands'
    async def action(name, args, identity):
        return await client.post(endpoint, json={'id': identity, 'action': name, 'args': args}, headers=headers)
    started = await action('assignment.start', {}, 'start')
    assert started.status == 200
    assert (await started.json())['result']['assignment']['revision'] == 1
    changed = await action('assignment.set', {'expectedRevision': 1, 'maxTotalTokens': 100}, 'set')
    assert changed.status == 200
    assert (await (await action('assignment.set', {'expectedRevision': 1, 'maxTotalTokens': 100}, 'set')).json())['duplicate']
    assert (await action('assignment.stop', {'sessionId': selected, 'expectedRevision': 2}, 'wrong')).status == 400
    stopped = await action('assignment.stop', {'expectedRevision': 2}, 'stop')
    assert (await stopped.json())['result']['assignment']['status'] == 'stopped'
    assert service.state['selectedSessionId'] == selected
    assert service.assignments.current(service._session(selected)) is None


async def test_tui_can_prepare_explicit_chat_without_changing_selection_or_submitting(authenticated_client, tmp_path):
    runtime = Runtime()
    warmed = []
    arrived = asyncio.Event()
    async def prewarm(session, emit):
        warmed.append(session['id'])
        await emit('runtime.warmth', {'sessionId': session['id'], 'status': 'warm'})
        arrived.set()
    runtime.prewarm = prewarm
    app = await create_app(tmp_path/'app', workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    service = app['service']
    await service.dispatch('session.create', {})
    target = service.state['selectedSessionId']
    await service.dispatch('session.create', {})
    selected = service.state['selectedSessionId']
    await client.post('/api/clients/attach', json={'clientId': 'terminal', 'kind': 'tui'})
    headers = {'X-Amplifier-Client': 'terminal'}
    endpoint = f'/api/sessions/{target}/commands'
    payload = {'id': 'prepare-once', 'action': 'session.warm', 'args': {}}
    response = await client.post(endpoint, json=payload, headers=headers)
    assert response.status == 200 and (await response.json())['accepted']
    await asyncio.wait_for(arrived.wait(), 2)
    response = await client.post(endpoint, json=payload, headers=headers)
    assert (await response.json())['duplicate']
    response = await client.get('/api/state', headers=headers)
    assert (await response.json())['selectedSessionId'] == selected
    assert warmed == [target] and not runtime.sent
    assert service._session(target)['preparation']['status'] == 'warm'


async def test_delayed_send_survives_navigation_disconnect_and_late_drafts(live):
    service, first, second = live
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.runtime.send
    async def delayed(*args):
        entered.set()
        await release.wait()
        await original(*args)
    service.runtime.send = delayed
    await command(service, "browser-a", "session.select", {"id": first})
    await command(service, "browser-a", "view.update", {"patch": {"draft": "Sent from first"}})
    task = asyncio.create_task(command(service, "browser-a", "conversation.send",
        {"text": "Sent from first"}, command_id="slow-input"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await command(service, "browser-a", "session.select", {"id": second})
        await command(service, "browser-a", "view.update", {"sessionId": second, "patch": {"draft": "Keep second"}})
        await command(service, "browser-b", "session.select", {"id": first})
        await command(service, "browser-b", "view.update", {"patch": {"draft": "Keep other device"}})
    finally:
        release.set()
        await task
    assert service.runtime.sent[0][0] == first
    assert snapshot(service, "browser-a")["view"]["draft"] == "Keep second"
    await command(service, "browser-a", "session.select", {"id": first})
    assert snapshot(service, "browser-a")["view"]["draft"] == ""
    assert snapshot(service, "browser-b")["view"]["draft"] == "Keep other device"


async def test_concurrent_approval_answers_accept_only_one(live):
    service, first, _ = live
    accepted = []
    async def approve(*args):
        accepted.append(args)
    service.runtime.approval = approve
    await service.on_runtime_event("approval.requested", {"sessionId": first, "id": "permission", "prompt": "Allow tool?"})
    outcomes = await asyncio.gather(*[
        command(service, client, "approval.respond", {"sessionId": first, "id": "permission", "decision": decision},
                command_id="answer-" + client)
        for client, decision in (("browser-a", "allow"), ("browser-b", "deny"))
    ], return_exceptions=True)
    await asyncio.gather(*service.tasks)
    assert sum(isinstance(result, AppError) and result.status == 409 for result in outcomes) == 1
    assert len(accepted) == 1
    for client in ("browser-a", "browser-b"):
        with service.clients.bind(client):
            state = service.browser_state(session_id=first)
        assert next(s for s in state["sessions"] if s["id"] == first)["approvals"][0]["status"] == accepted[0][2]


async def test_attachments_and_canvas_controls_stay_with_client(live):
    service, first, _ = live
    for client in ("browser-a", "browser-b"):
        await command(service, client, "session.select", {"id": first})
    result = await command(service, "browser-a", "attachment.add",
        {"sessionId": first, "name": "private.txt", "base64": "cHJpdmF0ZQ=="})
    attached = next(s for s in result["state"]["sessions"] if s["id"] == first)["draftAttachments"][0]["id"]
    assert next(s for s in snapshot(service, "browser-b")["sessions"] if s["id"] == first)["draftAttachments"] == []
    with pytest.raises(AppError):
        await command(service, "browser-b", "conversation.send", {"sessionId": first, "text": "Other", "attachmentIds": [attached]})
    await command(service, "browser-a", "canvas.show", {"kind": "text", "title": "Shared artifact", "content": "Shared contents"})
    identity = snapshot(service, "browser-a")["canvas"]["id"]
    await command(service, "browser-b", "canvas.select", {"id": identity})
    await command(service, "browser-a", "canvas.view", {"id": identity, "patch": {"reload": 77}})
    assert snapshot(service, "browser-b")["canvas"].get("view", {}).get("reload") != 77
    await command(service, "browser-a", "canvas.tabClose", {"id": identity})
    a, b = snapshot(service, "browser-a"), snapshot(service, "browser-b")
    assert not next(row for row in a["canvasArtifacts"] if row["id"] == identity)["tabOpen"]
    assert next(row for row in b["canvasArtifacts"] if row["id"] == identity)["tabOpen"]
    assert b["canvas"]["id"] == identity


async def test_shell_shares_client_identity_and_does_not_pollute_session_stream(live):
    service, first, second = live
    await command(service, "browser-a", "session.select", {"id": first})
    await command(service, "browser-b", "session.select", {"id": second})
    for client, selected in (("browser-a", first), ("browser-b", second)):
        result = await command(service, client, "shell.query", {"clientId": client, "instanceId": "chats"})
        assert result["result"]["selectedSessionId"] == selected
    with service.clients.bind("browser-a"):
        stream = service.subscribe(session_id=first)
        shell_stream = service.subscribe()
    try:
        await command(service, "browser-a", "shell.view.update",
            {"clientId": "browser-a", "instanceId": "chats", "patch": {"navFilter": "First"}})
        assert stream.empty()
        assert shell_stream.get_nowait()["shellClientId"] == "browser-a"
        service.clients.attach("reloaded-shell", resume="browser-a")
        result = await command(service, "reloaded-shell", "shell.query", {"clientId": "reloaded-shell", "instanceId": "chats"})
        assert result["result"]["view"]["navFilter"] == "First"
        with pytest.raises(AppError, match="different client"):
            await command(service, "browser-b", "shell.query", {"clientId": "browser-a", "instanceId": "chats"})
    finally:
        service.unsubscribe(stream)
        service.unsubscribe(shell_stream)


async def test_recent_origin_choice_is_private_per_client_instance_and_reload(live):
    from copy import deepcopy
    service, first, second = live
    root = service._session(second)
    root['collaboration'] = {'creatorSessionId': first, 'requestId': 'fixture-commission',
                             'brief': 'Private task brief', 'grantId': 'fixture-private-grant'}
    service._publish()
    await command(service, 'browser-a', 'session.select', {'id': first})
    await command(service, 'browser-b', 'session.select', {'id': first})
    # Use the supported composition transition to admit a second mounted list.
    inspected = (await command(service, 'browser-a', 'shell.inspect', {'clientId': 'browser-a'}))['result']
    composition = deepcopy(inspected['composition'])
    composition['instances'].append({'id': 'second-chats', 'package': 'builtin.chats', 'slot': 'navigation'})
    prepared = (await command(service, 'browser-a', 'shell.changes.prepare', {
        'clientId': 'browser-a', 'expectedRevision': inspected['revision'], 'composition': composition}))['result']
    await command(service, 'browser-a', 'shell.changes.apply', {
        'clientId': 'browser-a', 'expectedRevision': inspected['revision'], 'changeId': prepared['id']})
    async def query(client, instance='chats'):
        return (await command(service, client, 'shell.query', {'clientId': client, 'instanceId': instance}))['result']
    before = deepcopy(service._state['sessions'])
    assert second not in [row['id'] for row in (await query('browser-a'))['recentShortcuts']]
    await command(service, 'browser-a', 'shell.view.update', {
        'clientId': 'browser-a', 'instanceId': 'chats', 'patch': {'navShowAgentCreated': True}})
    assert second in [row['id'] for row in (await query('browser-a'))['recentShortcuts']]
    assert second not in [row['id'] for row in (await query('browser-a', 'second-chats'))['recentShortcuts']]
    assert second not in [row['id'] for row in (await query('browser-b'))['recentShortcuts']]
    service.clients.attach('reloaded-origin', resume='browser-a')
    restored = await query('reloaded-origin')
    assert restored['view']['navShowAgentCreated'] is True
    assert second in [row['id'] for row in restored['recentShortcuts']]
    assert all('collaboration' not in row for row in restored['recentShortcuts'])
    assert service._state['sessions'] == before
    assert not service.runtime.started and not service.runtime.sent


async def test_python_terminal_adapter_uses_real_http_without_owning_runtime(authenticated_client, tmp_path):
    from amplifier_web.session_client import SessionClient
    runtime = Runtime()
    app = await create_app(tmp_path / "app", workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, preload_providers=False)
    transport = await authenticated_client(app)
    async with SessionClient(str(transport.make_url("")).rstrip("/"), app["control_token"], "python-tui") as client:
        created = await client.create_session({"title": "Terminal session"}, command_id="create-terminal")
        identity = created["state"]["selectedSessionId"]
        assert any(row["id"] == identity for row in (await client.sessions())["items"])
        stream = client.snapshots(identity, reconnect=False)
        assert (await anext(stream))["session"]["id"] == identity
        await stream.aclose()
        for _ in range(2):
            await client.command(identity, "conversation.send", {"text": "Terminal input"}, command_id="terminal-once")
        await app["service"].on_runtime_event("assistant.message", {"sessionId": identity, "text": "Large 雪" * 40000})
        stream = client.snapshots(identity, reconnect=False)
        large = await anext(stream)
        await stream.aclose()
        assert large["session"]["messages"][-1]["text"] == "Large 雪" * 40000
        current = await client.snapshot(identity)
        assert sum(message["text"] == "Terminal input" for message in current["session"]["messages"]) == 1
    assert len(runtime.sent) == 1 and runtime.stopped == []


async def test_terminal_adapter_preserves_rejection_in_duplicate_http_receipt(authenticated_client, tmp_path):
    from amplifier_web.session_client import SessionClient, SessionClientError
    from amplifier_web.runtime import SessionInUseError
    class LockedRuntime(Runtime):
        async def send(self, *args):
            self.sent.append(args)
            raise SessionInUseError({'app':'fixture-cli'})
    runtime = LockedRuntime()
    app = await create_app(tmp_path / 'app', workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, preload_providers=False)
    transport = await authenticated_client(app)
    async with SessionClient(str(transport.make_url('')).rstrip('/'), app['control_token'], 'retry-tui') as client:
        created = await client.create_session({}, command_id='create-rejected')
        identity = created['state']['selectedSessionId']
        for attempt in range(2):
            with pytest.raises(SessionClientError) as rejected:
                await client.command(identity, 'conversation.send', {'text':'Rejected input'}, command_id='rejected-once')
            assert rejected.value.status == 409 and rejected.value.payload['code'] == 'session_busy'
            if attempt:
                assert rejected.value.payload['duplicate'] is True
    assert len(runtime.sent) == 1


async def test_shared_configuration_refresh_invalidates_all_client_views(live):
    from amplifier_web.preferences import SettingsStore
    service, first, _ = live
    for client in ("browser-a", "browser-b"):
        await command(service, client, "session.select", {"id": first})
        await command(service, client, "view.update", {"patch": {"draft": client + " private draft"}})
        snapshot(service, client)  # Populate independent cached projections.
    SettingsStore(service.data_dir).update(service.default_workspace, "global",
        lambda settings: settings.update(bundle={"active": "changed-by-cli"}))
    for client in ("browser-a", "browser-b"):
        current = snapshot(service, client)
        assert current["settings"]["bundle"] == "changed-by-cli"
        assert current["view"]["draft"] == client + " private draft"
    result = await command(service, "browser-a", "session.create", {})
    created = next(row for row in result["state"]["sessions"] if row["id"] == result["state"]["selectedSessionId"])
    assert created["bundle"] == "changed-by-cli"
    assert snapshot(service, "browser-b")["selectedSessionId"] == first


async def test_send_retry_after_client_reload_does_not_repeat_and_preserves_new_identical_draft(live):
    service, first, _ = live
    await command(service, 'browser-a', 'session.select', {'id':first})
    await command(service, 'browser-b', 'session.select', {'id':first})
    await command(service, 'browser-a', 'view.update', {'patch':{'draft':'Same text typed for the next request'}})
    args={'sessionId':first,'text':'Same text typed for the next request','preserveDraft':True}
    await command(service, 'browser-a', 'conversation.send', args, command_id='reload-safe-send')
    assert snapshot(service,'browser-a')['view']['draft']=='Same text typed for the next request'
    duplicate=await command(service, 'browser-b', 'conversation.send', args, command_id='reload-safe-send')
    assert duplicate['duplicate'] is True
    assert len(service.runtime.sent)==1


async def test_tentative_send_receipt_is_not_runtime_confirmation(live):
    service, first, _ = live
    entered, release = asyncio.Event(), asyncio.Event()
    original = service.runtime.send
    async def delayed(*args):
        entered.set()
        await release.wait()
        await original(*args)
    service.runtime.send = delayed
    args={'sessionId':first,'text':'One input','preserveDraft':True}
    task=asyncio.create_task(command(service,'browser-a','conversation.send',args,command_id='pending-delivery'))
    await entered.wait()
    duplicate=await command(service,'browser-b','conversation.send',args,command_id='pending-delivery')
    assert duplicate['duplicate'] and duplicate['delivery']=='sending'
    assert service._session(first)['messages'][-1]['delivery']['status']=='sending'
    release.set();result=await task
    assert result['delivery']=='accepted'
    duplicate=await command(service,'browser-b','conversation.send',args,command_id='pending-delivery')
    assert duplicate['delivery']=='accepted' and len(service.runtime.sent)==1


async def test_uncertain_send_restart_never_replays_input(tmp_path):
    class Disconnect(Runtime):
        async def send(self,*args):raise RuntimeError('Disconnected before acknowledgement')
    service=AppService(tmp_path,Disconnect(),workspace=tmp_path)
    await service.dispatch('session.create',{})
    sid=service._session()['id'];args={'sessionId':sid,'text':'Unknown result','preserveDraft':True}
    with pytest.raises(RuntimeError):await service.dispatch('conversation.send',args,command_id='uncertain')
    assert service._session()['messages'][-1]['delivery']['status']=='unknown'
    await service.close()
    restored=AppService(tmp_path,Runtime(),workspace=tmp_path)
    try:
        duplicate=await restored.dispatch('conversation.send',args,command_id='uncertain')
        assert duplicate['delivery']=='unknown' and duplicate['duplicate']
        assert restored.runtime.sent==[]
    finally:await restored.close()


async def test_session_commands_share_one_shot_watch_retry_scope_and_private_state(authenticated_client, tmp_path):
    runtime = Runtime()
    async def admit(*args):
        raise AssertionError('A passive pending watch must not run the target')
    runtime.collaboration_input = admit
    app = await create_app(tmp_path/'app', workspace=tmp_path, runtime=runtime,
        voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Requester'})
    owner = service._session()['id']
    await service.dispatch('session.create', {'title': 'Observed'})
    target = service._session()['id']
    await client.post('/api/clients/attach', json={'clientId': 'watch-terminal', 'kind': 'tui'})
    headers = {'X-Amplifier-Client': 'watch-terminal'}
    endpoint = f'/api/sessions/{owner}/commands'
    args = {'targetSessionId': target, 'condition': 'status_changed', 'expiresInSeconds': 60}
    async def action(name, args, identity):
        return await client.post(endpoint, json={'id': identity, 'action': name, 'args': args}, headers=headers)
    response = await action('coordination.watch', args, 'watch-command')
    assert response.status == 200
    assert (await response.json())['watch']['status'] == 'waiting'
    assert (await (await action('coordination.watch', args, 'watch-command')).json())['duplicate']
    assert (await action('coordination.watch', {**args, 'sessionId': target}, 'wrong-scope')).status == 400
    read = await action('coordination.watch.read', {'watchId': 'watch-command'}, 'read')
    assert (await read.json())['result']['watch']['status'] == 'waiting'
    cancelled = await action('coordination.watch.cancel', {'watchId': 'watch-command'}, 'cancel')
    assert (await cancelled.json())['result']['status'] == 'cancelled'
    assert service.state['selectedSessionId'] == target


@pytest.mark.parametrize('action', ['coordination.recap', 'coordination.diagnostics'])
async def test_observation_reads_share_session_http_scope_without_moving_clients(authenticated_client, tmp_path, action):
    app = await create_app(tmp_path/'app', workspace=tmp_path, runtime=Runtime(),
        voice=False, background_updates=False, preload_providers=False)
    client = await authenticated_client(app)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Owner'})
    owner = service._session()['id']
    await service.dispatch('session.create', {'title': 'Other selected chat'})
    other = service._session()['id']
    await client.post('/api/clients/attach', json={'clientId': 'observation-reader', 'kind': 'tui'})
    headers = {'X-Amplifier-Client': 'observation-reader'}
    endpoint = f'/api/sessions/{owner}/commands'
    response = await client.post(endpoint, headers=headers, json={'id': 'passive-read', 'action': action, 'args': {}})
    assert response.status == 200, await response.text()
    assert (await response.json())['result']
    mismatch = await client.post(endpoint, headers=headers, json={'id': 'wrong-root', 'action': action, 'args': {'sessionId': other}})
    assert mismatch.status == 400
    assert service.state['selectedSessionId'] == other and not service.runtime.sent


async def test_configuration_grant_actions_share_session_http_scope(authenticated_client,tmp_path,monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME',str(tmp_path/'native'))
    app=await create_app(tmp_path/'app',workspace=tmp_path,runtime=Runtime(),voice=False,background_updates=False)
    transport=await authenticated_client(app)
    await transport.post('/api/clients/attach',json={'clientId':'capability-tui','kind':'tui','protocolVersion':1})
    headers={'X-Amplifier-Client':'capability-tui'}
    service=app['service']
    for title in ('Owner','Peer'):
        await service.dispatch('session.create',{'title':title})
    owner,peer=service.state['sessions']
    body={'id':'http-grant','action':'capability.grant','args':{'effects':['file_access'],'scopes':['local'],'reason':'Explicit HTTP user setup'}}
    response=await transport.post(f"/api/sessions/{owner['id']}/commands",headers=headers,json=body)
    assert response.status==200,await response.text()
    grant=(await response.json())['result']
    response=await transport.post(f"/api/sessions/{owner['id']}/commands",headers=headers,json=body)
    assert (await response.json())['duplicate']
    response=await transport.post(f"/api/sessions/{peer['id']}/commands",headers=headers,json={'id':'foreign-revoke','action':'capability.revoke',
        'args':{'id':grant['id'],'expectedRevision':grant['revision']}})
    assert response.status==403
    response=await transport.post(f"/api/sessions/{owner['id']}/commands",headers=headers,json={'id':'http-revoke','action':'capability.revoke',
        'args':{'id':grant['id'],'expectedRevision':grant['revision']}})
    assert response.status==200,await response.text()
    assert (await response.json())['result']['status']=='revoked'
