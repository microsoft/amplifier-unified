"""Malformed public tool envelopes fail before any host action or context access."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.app_guidance import install_app_access


async def mounted_tool(bridge):
    capabilities, tools = {}, {}

    async def mount(kind, tool, name):
        tools[name] = tool

    coordinator = SimpleNamespace(
        get=lambda kind: tools if kind == 'tools' else None,
        get_capability=capabilities.get, register_capability=capabilities.__setitem__,
        mount=mount, hooks=SimpleNamespace(register=lambda *args, **kwargs: None))
    await install_app_access(coordinator, bridge, execution_role='root')
    return tools['app_control']


async def test_link_target_never_dispatches_or_reads_context_locally():
    bridge = AsyncMock(return_value={"availability": "online"})
    tool = await mounted_tool(bridge)
    target = {"instanceId": "a" * 32}
    for operation, args in (
        ("dispatch", {"action": "session.create", "target": target}),
        ("history", {"target": target}),
        ("context.read", {"target": None}),
        ("context.focus", {"target": target}),
    ):
        refused = await tool.execute({"operation": operation, "args": args})
        assert refused.success is False and refused.error["code"] == "link_unsupported"
    bridge.assert_not_called()
    observed = await tool.execute({"operation": "get_state", "args": {"target": target}})
    assert observed.success and observed.output == {"availability": "online"}
    bridge.assert_awaited_once_with("get_state", {"target": target})


async def test_mounted_app_reads_overlap_without_loosening_other_operations():
    import asyncio
    from amplifier_module_loop_live.dispatch import GuardedTool

    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def bridge(operation, args):
        calls.append(operation)
        if len(calls) == 3:
            entered.set()
        await release.wait()
        return {'operation': operation}
    tool = await mounted_tool(bridge)
    # Context reads retain image/delivery receipts and dispatch may mutate state.
    for operation in ('context.read', 'context.focus', 'dispatch', 'unknown'):
        assert not tool.allows_concurrent_execution({'operation': operation})
    wrapped = GuardedTool(tool, asyncio.Lock())
    tasks = [asyncio.create_task(wrapped.execute({'operation': operation}))
             for operation in ('get_state', 'list_actions', 'history')]
    try:
        await asyncio.wait_for(entered.wait(), 1)
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert [result.output['operation'] for result in results] == calls
    assert all(result.success for result in results)


@pytest.mark.parametrize('payload,path,correction', [
    (None, '', 'must be an object'),
    ({}, '/operation', 'operation must be one of'),
    ({'operation': []}, '/operation', 'operation must be one of'),
    ({'operation': 'unknown'}, '/operation', 'operation must be one of'),
    ({'operation': 'dispatch', 'parameters': {'action': 'session.rename'}}, '/parameters', 'top-level args, not parameters'),
    ({'operation': 'dispatch', 'action': 'session.rename'}, '', 'Only operation and args'),
    ({'operation': 'dispatch'}, '/args', 'requires a top-level args object'),
    ({'operation': 'dispatch', 'args': {}}, '/args/action', 'nonempty action string'),
    ({'operation': 'dispatch', 'args': {'action': None}}, '/args/action', 'nonempty action string'),
    ({'operation': 'dispatch', 'args': {'action': 3}}, '/args/action', 'nonempty action string'),
    ({'operation': 'dispatch', 'args': {'action': ' '}}, '/args/action', 'nonempty action string'),
    ({'operation': 'dispatch', 'args': {'action': 'session.rename', 'parameters': {'title': 'Lost'}}}, '/args/parameters', 'args.args, not args.parameters'),
])
async def test_malformed_envelope_never_reaches_bridge(payload, path, correction):
    bridge = AsyncMock()
    tool = await mounted_tool(bridge)
    before = deepcopy(payload)
    result = await tool.execute(payload)
    assert not result.success
    assert result.error['code'] == 'invalid_app_control_input'
    assert result.error['path'] == path
    assert result.error['effect'] == 'none'
    assert correction in result.error['message']
    assert '{"operation":"dispatch","args":{"action":"ACTION_NAME","args":{}}}' in result.error['message']
    assert payload == before
    bridge.assert_not_awaited()


@pytest.mark.parametrize("exc", [TimeoutError(), ConnectionError(), RuntimeError(), ValueError("  ")])
async def test_empty_errors_are_actionable_without_claiming_no_effect(exc):
    bridge = AsyncMock(side_effect=exc)
    tool = await mounted_tool(bridge)
    result = await tool.execute({"operation": "dispatch", "args": {
        "action": "session.rename", "id": "stable-command", "args": {"title": "Private value"}}})
    assert not result.success and result.error["message"].strip()
    assert "Check saved state" in result.error["message"]
    assert "do not automatically replay" in result.error["message"]
    assert result.error.get("effect") != "none"
    assert "Private value" not in str(result.error)
    bridge.assert_awaited_once()


async def test_nonempty_error_text_is_preserved():
    tool = await mounted_tool(AsyncMock(side_effect=ValueError("Exact original diagnostic")))
    result = await tool.execute({"operation": "get_state"})
    assert result.error == {"message": "Exact original diagnostic"}


@pytest.mark.parametrize("exc", [TimeoutError(), RuntimeError(), ValueError("Original error")])
async def test_image_selection_error_fields_survive_diagnostic_fallback(exc):
    tool = await mounted_tool(AsyncMock(side_effect=exc))
    result = await tool.execute({"operation": "dispatch", "args": {"action": "outputs.images", "args": {}}})
    assert not result.success
    assert result.error["imageSelectionUnchanged"] is True
    assert "activeImages" in result.error
    assert result.error["message"].endswith("The current image selection is unchanged.")
    assert result.error["message"].split(" The current")[0].strip()


@pytest.mark.parametrize('value', [None, [], 'text', 1, False])
@pytest.mark.parametrize('operation', ['dispatch', 'get_state', 'context.read', 'context.focus'])
async def test_wrong_type_operation_args_never_reaches_bridge(value, operation):
    bridge = AsyncMock()
    tool = await mounted_tool(bridge)
    result = await tool.execute({'operation': operation, 'args': value})
    assert not result.success and result.error['path'] == '/args'
    assert result.error['effect'] == 'none'
    bridge.assert_not_awaited()


@pytest.mark.parametrize('value', [None, [], 'text', 1, False])
async def test_wrong_type_action_args_never_reaches_bridge(value):
    bridge = AsyncMock()
    tool = await mounted_tool(bridge)
    result = await tool.execute({'operation': 'dispatch', 'args': {'action': 'session.rename', 'args': value}})
    assert not result.success and result.error['path'] == '/args/args'
    assert result.error['effect'] == 'none'
    bridge.assert_not_awaited()


@pytest.mark.parametrize('payload,expected_args', [
    ({'operation': 'dispatch', 'args': {'action': 'session.rename', 'args': {'id': 'chat', 'title': 'New'}, 'id': 'stable-command', 'expectedRevision': 12}},
     {'action': 'session.rename', 'args': {'id': 'chat', 'title': 'New'}, 'id': 'stable-command', 'expectedRevision': 12}),
    ({'operation': 'dispatch', 'args': {'action': 'canvas.close'}}, {'action': 'canvas.close'}),
    ({'operation': 'get_state'}, {}),
    ({'operation': 'get_state', 'args': {'path': '/sessions/17/title', 'revision': 12, 'directoryRevision': 'observed-directory'}},
     {'path': '/sessions/17/title', 'revision': 12, 'directoryRevision': 'observed-directory'}),
    ({'operation': 'list_actions', 'args': {'prefix': 'session.'}}, {'prefix': 'session.'}),
])
async def test_valid_requests_preserve_exact_model_args(payload, expected_args):
    receipt = {'ok': True, 'revision': 13, 'commandId': 'stable-command'}
    bridge = AsyncMock(return_value=receipt)
    tool = await mounted_tool(bridge)
    before = deepcopy(payload)
    result = await tool.execute(payload)
    assert result.success and result.output == receipt
    assert payload == before
    bridge.assert_awaited_once_with(payload['operation'], expected_args)


async def test_wrong_envelope_cannot_mutate_real_app_then_corrected_request_can(tmp_path):
    from amplifier_web.service import AppService

    runtime = SimpleNamespace(close=AsyncMock())
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session_id = app._session()['id']
        async def real_bridge(operation, args):
            return await app.app_bridge(operation, args, session_id)

        bridge = AsyncMock(side_effect=real_bridge)
        tool = await mounted_tool(bridge)
        title, revision = app._session()['title'], app.state['revision']
        action = {'action': 'session.rename', 'args': {'id': session_id, 'title': 'Renamed'}}
        result = await tool.execute({'operation': 'dispatch', 'parameters': action, 'args': action})
        assert not result.success  # Even a valid args sibling cannot rescue a malformed envelope.
        bridge.assert_not_awaited()
        assert app._session()['title'] == title and app.state['revision'] == revision
        result = await tool.execute({'operation': 'dispatch', 'args': action})
        assert result.success
        assert app._session()['title'] == 'Renamed'
        bridge.assert_awaited_once_with('dispatch', action)
    finally:
        await app.close()


async def test_reported_theme_envelope_has_executable_read_only_recovery(tmp_path):
    from amplifier_web.service import AppService

    app = AppService(tmp_path, SimpleNamespace(close=AsyncMock()), workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session_id = app._session()['id']
        async def real_bridge(operation, args):
            return await app.app_bridge(operation, args, session_id)
        bridge = AsyncMock(side_effect=real_bridge)
        tool = await mounted_tool(bridge)
        before = deepcopy(app.state)
        result = await tool.execute({'operation': 'list_actions', 'parameters': {'prefix': 'theme.'}})
        assert not result.success and result.error['effect'] == 'none'
        bridge.assert_not_awaited()
        assert app.state == before
        correction = result.error['recovery']
        assert correction == {'operation': 'list_actions', 'args': {'prefix': 'theme.'}}
        result = await tool.execute(correction)
        assert result.success
        listing = next(row for row in result.output['items'] if row['name'] == 'theme.list')
        assert listing['inputSchema'] == {
            'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
        bridge.assert_awaited_once_with('list_actions', {'prefix': 'theme.'})
        assert app.state == before
        # Discovery must lead to a current read-only control, not a retired apply.
        action = {'action': listing['name'], 'args': {}}
        result = await tool.execute({'operation': 'dispatch', 'args': action})
        assert result.success and result.output['accepted']
        assert result.output['effects'] == []
        assert result.output['result']['items'] and not result.output['result']['errors']
        assert all('css' not in row for row in result.output['result']['items'])
        assert bridge.await_count == 2
        bridge.assert_awaited_with('dispatch', action)
        assert app.state == before
    finally:
        await app.close()


async def test_malformed_mutation_suggests_discovery_and_never_echoes_action_arguments():
    bridge = AsyncMock()
    tool = await mounted_tool(bridge)
    result = await tool.execute({'operation': 'dispatch', 'parameters': {
        'action': 'theme.apply', 'args': {'css': 'private payload'}}})
    assert result.error['recovery'] == {'operation': 'list_actions', 'args': {'prefix': 'theme.'}}
    assert 'private payload' not in str(result.error)
    bridge.assert_not_awaited()


async def mounted_tools(bridge):
    capabilities, tools = {}, {}

    async def mount(kind, tool, name):
        tools[name] = tool

    coordinator = SimpleNamespace(
        get=lambda kind: tools if kind == 'tools' else None,
        get_capability=capabilities.get, register_capability=capabilities.__setitem__,
        mount=mount, hooks=SimpleNamespace(register=lambda *args, **kwargs: None))
    await install_app_access(coordinator, bridge, execution_role='root')
    return tools


@pytest.mark.parametrize('payload,path,fragment', [
    (None, '', 'must be an object'),
    ({}, '/operation', 'operation must be one of'),
    ({'operation': ['status']}, '/operation', 'operation must be one of'),
    ({'operation': 'unknown'}, '/operation', 'operation must be one of'),
    ({'operation': 'call', 'parameters': {}}, '/parameters', 'Use params, not parameters'),
    ({'operation': 'call', 'extra': 1}, '', 'Unsupported field'),
    ({'operation': 'call', 'method': 'browser.observe', 'target': {'id': 'tab-1'}}, '', 'Unsupported field'),
    ({'operation': 'targets', 'method': 'browser.targets'}, '', 'Unsupported field'),
    ({'operation': 'call'}, '/method', 'nonempty method string'),
    ({'operation': 'call', 'method': 'browser.open', 'params': 'bad'}, '/params', 'must be an object'),
    ({'operation': 'perform'}, '/params', 'requires a params object'),
    ({'operation': 'decide'}, '/params', 'requires a params object'),
    ({'operation': 'targets', 'kind': 'invalid'}, '/kind', 'all, browser, desktop'),
    ({'operation': 'targets', 'kind': ['browser']}, '/kind', 'all, browser, desktop'),
    ({'operation': 'targets', 'kind': {'browser': True}}, '/kind', 'all, browser, desktop'),
    ({'operation': 'targets', 'kind': None}, '/kind', 'all, browser, desktop'),
    ({'operation': 'targets', 'offset': -1}, '/offset', 'non-negative integer'),
    ({'operation': 'targets', 'offset': True}, '/offset', 'non-negative integer'),
    ({'operation': 'targets', 'limit': 0}, '/limit', 'between 1 and 200'),
    ({'operation': 'targets', 'limit': True}, '/limit', 'between 1 and 200'),
    ({'operation': 'targets', 'includeHidden': 'yes'}, '/includeHidden', 'must be a boolean'),
    ({'operation': 'preview', 'target': 'not-an-object'}, '/target', 'must be an object'),
    ({'operation': 'targets', 'deviceId': ' '}, '/deviceId', 'nonempty string'),
    ({'operation': 'interrupt', 'deviceId': 'reach-1'}, '', 'Unsupported field'),
])
async def test_computers_tool_rejects_malformed_input_without_calling_bridge(payload, path, fragment):
    bridge = AsyncMock()
    tools = await mounted_tools(bridge)
    assert 'computer' not in tools
    result = await tools['computers'].execute(payload)
    assert result.success is False
    assert result.error['code'] == 'invalid_computer_input'
    assert result.error['path'] == path
    assert result.error['effect'] == 'none'
    assert fragment in result.error['message']
    bridge.assert_not_awaited()


async def test_computers_tool_routes_flat_operations_and_returns_typed_images():
    from tests.test_computer_visual import PNG

    bridge = AsyncMock(side_effect=[
        {'accepted': True, 'result': {'devices': [{'id': 'reach-local', 'state': 'ready'}]}},
        {'accepted': True, 'result': {'targets': [{'kind': 'browser', 'label': 'App'}], 'total': 1, 'offset': 0, 'nextOffset': None, 'truncated': False}},
        {'accepted': True, 'result': {'content': [{'type': 'text', 'text': '{"methods": []}'}]}},
        {'accepted': True, 'result': {'content': [{'type': 'text', 'text': '{"ok": true}'}, {'type': 'image', 'mimeType': 'image/png', 'data': PNG}]}},
        {'accepted': True, 'result': {'image': {'type': 'image', 'mimeType': 'image/png', 'data': PNG}}},
        {'accepted': True, 'result': {'selected': {'deviceId': 'reach-local'}}},
        {'accepted': True, 'result': {'state': 'interrupted'}},
        {'accepted': True, 'result': {'content': [{'type': 'text', 'text': '{"done": true}'}]}},
        {'accepted': True, 'result': {'content': [{'type': 'text', 'text': '{"choice": "a"}'}]}},
    ])
    tools = await mounted_tools(bridge)
    computers = tools['computers']
    for op in ('status', 'targets', 'methods', 'interrupt'):
        assert computers.allows_concurrent_execution({'operation': op}) is True
    for op in ('call', 'preview', 'select', 'perform', 'decide'):
        assert computers.allows_concurrent_execution({'operation': op}) is False

    assert (await computers.execute({'operation': 'status'})).success is True
    assert (await computers.execute({'operation': 'targets', 'kind': 'browser', 'query': 'app', 'offset': 5, 'limit': 10})).success is True
    assert (await computers.execute({'operation': 'methods'})).success is True
    observed = await computers.execute({'operation': 'call', 'method': ' browser.observe ', 'params': {'target': {'id': 'tab-1'}}, 'id': 'obs-1'})
    assert observed.success is True and observed.content[-1].type == 'image'
    assert 'iVBOR' not in observed.content[0].text
    preview = await computers.execute({'operation': 'preview', 'target': {'id': 'tab-1'}})
    assert preview.success is True and preview.content[-1].type == 'image'
    assert (await computers.execute({'operation': 'select', 'target': {'id': 'tab-1'}})).success is True
    assert (await computers.execute({'operation': 'interrupt'})).success is True
    assert (await computers.execute({'operation': 'perform', 'params': {'goal': 'check'}})).success is True
    assert (await computers.execute({'operation': 'decide', 'params': {'question': 'ready?'}})).success is True

    assert [call.args for call in bridge.await_args_list] == [
        ('dispatch', {'action': 'computers.list', 'args': {}}),
        ('dispatch', {'action': 'computers.targets', 'args': {'kind': 'browser', 'query': 'app', 'offset': 5, 'limit': 10}}),
        ('dispatch', {'action': 'computers.call', 'args': {'name': 'amplifier_reach_methods', 'arguments': {}}}),
        ('dispatch', {'action': 'computers.call', 'args': {'name': 'amplifier_reach_call', 'arguments': {'method': 'browser.observe', 'params': {'target': {'id': 'tab-1'}}}}, 'id': 'obs-1'}),
        ('dispatch', {'action': 'computers.preview', 'args': {'target': {'id': 'tab-1'}}}),
        ('dispatch', {'action': 'computers.select', 'args': {'target': {'id': 'tab-1'}}}),
        ('dispatch', {'action': 'computers.interrupt', 'args': {}}),
        ('dispatch', {'action': 'computers.call', 'args': {'name': 'amplifier_reach_perform', 'arguments': {'goal': 'check'}}}),
        ('dispatch', {'action': 'computers.call', 'args': {'name': 'amplifier_reach_decide', 'arguments': {'question': 'ready?'}}}),
    ]


async def test_computers_tool_works_under_production_work_wrapper_without_double_consuming():
    import asyncio

    capabilities, tools = {}, {}
    bridge = AsyncMock(return_value={'accepted': True, 'result': {'devices': []}})

    async def work_check(name, arguments):
        return {'allowed': True}

    capabilities['web.work_effect_check'] = work_check

    async def mount(kind, tool, name):
        tools[name] = tool

    coordinator = SimpleNamespace(
        get=lambda kind: tools if kind == 'tools' else None,
        get_capability=capabilities.get, register_capability=capabilities.__setitem__,
        mount=mount, hooks=SimpleNamespace(register=lambda *args, **kwargs: None),
        _tool_dispatch_contexts={})
    await install_app_access(coordinator, bridge, execution_role='root')

    task = asyncio.current_task()
    coordinator._tool_dispatch_contexts[task] = {'tool_call_id': 'call-1'}
    first = await tools['computers'].execute({'operation': 'status'})
    assert first.success is True
    bridge.assert_awaited_once_with('dispatch', {'action': 'computers.list', 'args': {}})

    # Re-invoking the same consumed tool_call_id must still be fenced by WorkCheckedTool.
    replay = await tools['computers'].execute({'operation': 'status'})
    assert replay.success is False
    assert replay.error['code'] == 'tool_call_already_consumed'
    assert bridge.await_count == 1
