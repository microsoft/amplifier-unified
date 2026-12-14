"""Real service/receipt checks with explicitly synthetic authenticated-worker facts.

These tests cannot qualify native delivery, witness consumption or actual tool
execution. The adapter integration must supply its independently observed facts.
"""
import hashlib
import json
import asyncio

import pytest

from test_collaborative_workspaces import app, generation
from test_work_invocation import prepared_work, assert_available_commission, current_work, transport, retained_bytes
from test_workspace_work import read, revise, source


def tool_args():
    return {'toolName': 'write_file', 'toolInput': {'file_path': 'output.txt', 'content': 'exact'},
            'toolCallId': 'actual-dispatch-call'}


def trusted_fixture(child, required, args):
    """Test transport fixture, NOT a fake retained native/provider receipt."""
    digest = hashlib.sha256(json.dumps([args['toolName'], args['toolInput']],
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    origin = {'schemaVersion': 1, 'rootSessionId': child['id'], 'runtimeSessionId': child['id'],
              'generationId': required['generationId'], 'inputIds': required['inputIds'],
              'inputCoverage': 'complete', 'stopRevision': child.get('interruptionRevision', 0),
              'admittedCallId': 'llm:fixture-admission', 'attemptId': 'fixture-attempt',
              'fittedSha256': 'a' * 64}
    return {'status': 'available', 'complete': True, 'effectAuthorized': False,
            'version': required['version'], 'rootSessionId': child['id'],
            'generationId': required['generationId'], 'inputIds': required['inputIds'],
            'requirementCount': required['requirementCount'], 'coveredCount': required['requirementCount'],
            'attemptId': origin['attemptId'], 'requestSha256': origin['fittedSha256'],
            'origin': origin, 'toolCallId': args['toolCallId'], 'toolName': args['toolName'],
            'argsSha256': digest}


async def check(app, child, args, witness=None):
    binding = transport(child)
    if witness is not None:
        binding['_workOrigin'] = witness
    return await app.app_bridge('work.effect.check', {**args, **binding}, child['id'])


async def test_private_work_check_is_not_an_effect_or_ordinary_permission(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'effect-precondition')
    _, child = await assert_available_commission(app, owner, item, 'effect-commission')
    required = (await current_work(app, child))['required']
    args = tool_args(); before = retained_bytes(app); inputs = list(app.runtime.inputs)
    denied = await check(app, child, args)
    assert denied['applicable'] and not denied['allowed'] and denied['effectAuthorized'] is False
    witness = trusted_fixture(child, required, args)
    result = await check(app, child, args, witness)
    assert result['applicable'] and result['allowed'] and result['effectAuthorized'] is False
    assert result['requiredVersion'] == required['version']
    assert retained_bytes(app) == before and app.runtime.inputs == inputs


@pytest.mark.parametrize('fault', [
    'toolCallId', 'toolName', 'arguments', 'version', 'coverage', 'attempt',
    'generation', 'inputs', 'stop', 'admission', 'request'])
async def test_work_precondition_rejects_mismatched_origin(app, fault):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'effect-negative')
    _, child = await assert_available_commission(app, owner, item, 'effect-negative-commission')
    required = (await current_work(app, child))['required']; args = tool_args()
    witness = trusted_fixture(child, required, args)
    if fault in {'toolCallId', 'toolName', 'version'}: witness[fault] = 'different'
    elif fault == 'arguments': args['toolInput']['content'] = 'altered after originating request'
    elif fault == 'coverage': witness['coveredCount'] -= 1
    elif fault == 'attempt': witness['origin']['attemptId'] = 'other-attempt'
    elif fault == 'generation': witness['origin']['generationId'] = 'old-generation'
    elif fault == 'inputs': witness['origin']['inputIds'] = []
    elif fault == 'stop':
        await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id='effect-host-stop')
    elif fault == 'admission': witness['origin']['admittedCallId'] = None
    elif fault == 'request': witness['requestSha256'] = 'b' * 64
    before = retained_bytes(app)
    result = await check(app, child, args, witness)
    assert result['applicable'] and not result['allowed'] and result['effectAuthorized'] is False
    assert retained_bytes(app) == before


async def test_missing_work_association_cannot_become_an_ordinary_tool_exemption(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'missing-effect-association')
    created, child = await assert_available_commission(app, owner, item, 'missing-effect-commission')
    # Deliberate corruption, not a manufactured positive receipt.
    app.db.execute('DELETE FROM commands WHERE id=?', (created['initialInputId'],)); app.db.commit()
    result = await check(app, child, tool_args())
    assert result['applicable'] and not result['allowed'] and result['effectAuthorized'] is False
    recovery = {'toolName': 'app_control', 'toolInput': {'operation': 'dispatch', 'args': {
        'action': 'workspace.work.invocation', 'args': {'sessionId': child['id']}}}, 'toolCallId': 'recovery'}
    result = await check(app, child, recovery)
    assert result['allowed'] and result['effectAuthorized'] is False


async def test_local_worker_stop_counter_is_not_the_persistent_host_counter(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'local-stop-counter')
    _, child = await assert_available_commission(app, owner, item, 'local-stop-commission')
    required = (await current_work(app, child))['required']; args = tool_args()
    witness = trusted_fixture(child, required, args)
    witness['origin']['stopRevision'] = 3
    assert child.get('interruptionRevision', 0) == 0
    result = await check(app, child, args, witness)
    assert result['allowed'] and result['effectAuthorized'] is False
    await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id='local-stop-host-stop')
    result = await check(app, child, args, witness)
    assert not result['allowed'] and result['effectAuthorized'] is False


async def test_unrelated_root_preserves_ordinary_policy_and_model_witness_is_rejected(app):
    owner = app.state['sessions'][0]
    await generation(app, owner, 'ordinary-generation', ['ordinary-human-input'])
    result = await check(app, owner, tool_args())
    assert result['applicable'] is False and result['allowed'] and result['effectAuthorized'] is False
    from amplifier_web.service import AppError
    with pytest.raises(AppError, match='exact tool name'):
        await check(app, owner, {**tool_args(), 'witness': {'complete': True}})


async def test_safe_reporting_does_not_exempt_nested_effects(app):
    from amplifier_web.workspace_work_effects import recovery_read
    report = {'operation': 'dispatch', 'args': {'action': 'workspace.work.report', 'args': {}}}
    assert recovery_read('app_control', report)
    assert not recovery_read('app_control', {'operation': 'dispatch', 'args': {'action': 'workspace.work.revise'}})
    assert not recovery_read('app_control', {'operation': 'dispatch', 'args': {'action': 'runtime.control', 'args': {'operation': 'tool.invoke'}}})
    assert not recovery_read('bash', {'command': 'cat work.txt'})
    assert not recovery_read('tool_exec', {'code': 'await tools.write_file({})'})


@pytest.mark.parametrize('guarded,tool,allowed', [
    (True, 'tool_exec', True), (False, 'tool_exec', False),
    ('true', 'tool_exec', False), (True, 'write_file', False)])
async def test_programmatic_container_requires_exact_private_host_fact(app, guarded, tool, allowed):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'container-boundary')
    _, child = await assert_available_commission(app, owner, item, 'container-commission')
    args = {'toolName': tool, 'toolInput': {'code': 'await tools.read_file({})'}, 'toolCallId': 'container-call'}
    result = await app.app_bridge('work.effect.check', {
        **args, **transport(child), '_workDispatchGuarded': guarded}, child['id'])
    assert result['allowed'] is allowed and result['effectAuthorized'] is False
    from amplifier_web.service import AppError
    with pytest.raises(AppError, match='exact tool name'):
        await check(app, child, {**args, 'workDispatchGuarded': True})


@pytest.mark.parametrize('arguments', ['workspace.work.list', ['workspace.work.list']])
async def test_malformed_nested_tool_arguments_return_unavailable(app, arguments):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'malformed-effect')
    _, child = await assert_available_commission(app, owner, item, 'malformed-effect-commission')
    result = await check(app, child, {'toolName': 'app_control', 'toolInput': {
        'operation': 'dispatch', 'args': arguments}, 'toolCallId': 'malformed'})
    assert not result['allowed'] and result['effectAuthorized'] is False


async def test_same_witness_is_invalid_after_real_promise_change(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'promise-effect')
    _, child = await assert_available_commission(app, owner, item, 'promise-effect-commission')
    required = (await current_work(app, child))['required']; args = tool_args()
    witness = trusted_fixture(child, required, args)
    assert (await check(app, child, args, witness))['allowed']
    current = (await read(app, owner, item['id']))['item']
    await revise(app, owner, current, 'promise-effect-revision',
                 source=source(app, owner, 'New condition before effect.'),
                 constraints=['New condition before effect.'])
    before = retained_bytes(app)
    result = await check(app, child, args, witness)
    assert not result['allowed'] and result['effectAuthorized'] is False
    assert retained_bytes(app) == before


async def app_effect(app, child, action, args, command, witness=None):
    payload = {'action': action, 'args': args, 'id': command}
    envelope = transport(child)
    if witness is not None:
        envelope['_workOrigin'] = witness
    return await app.app_bridge('dispatch', {**payload, **envelope}, child['id'])


def app_witness(child, required, action, args, command):
    return trusted_fixture(child, required, {
        'toolName': 'app_control', 'toolInput': {'operation': 'dispatch', 'args': {
            'action': action, 'args': args, 'id': command}}, 'toolCallId': command + ':call'})


async def test_app_effect_requires_coverage_but_safe_reads_stay_available(app):
    from amplifier_web.service import AppError
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'app-effect')
    _, child = await assert_available_commission(app, owner, item, 'app-effect-commission')
    args = {'id': child['id'], 'pinned': True}
    before = retained_bytes(app)
    with pytest.raises(AppError, match='originating-call coverage'):
        await app_effect(app, child, 'session.pin', args, 'pin-uncovered')
    assert retained_bytes(app) == before
    read_result = await app_effect(app, child, 'workspace.work.invocation',
                                   {'sessionId': child['id']}, 'read-uncovered')
    assert read_result['accepted']
    required = (await current_work(app, child))['required']
    witness = app_witness(child, required, 'session.pin', args, 'pin-covered')
    result = await app_effect(app, child, 'session.pin', args, 'pin-covered', witness)
    assert result['accepted'] and child['id'] in app._state['pinnedSessionIds']


@pytest.mark.parametrize('public_mode', [None, 'receipt'])
async def test_private_receipt_hint_keeps_final_work_hash_exact(app, public_mode):
    from amplifier_web.service import AppError
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'receipt-hint')
    _, child = await assert_available_commission(app, owner, item, 'receipt-hint-commission')
    required = (await current_work(app, child))['required']
    payload = {'action': 'session.pin', 'args': {'id': child['id'], 'pinned': True}, 'id': 'hint-pin'}
    if public_mode is not None:
        payload['responseMode'] = public_mode
    witness = trusted_fixture(child, required, {'toolName': 'app_control',
        'toolInput': {'operation': 'dispatch', 'args': payload}, 'toolCallId': 'hint-pin:call'})
    envelope = {**transport(child), '_workOrigin': witness, '_responseMode': 'receipt'}
    before = retained_bytes(app)
    # Public response preferences remain identity-bound even though they affect
    # formatting only. A different body cannot borrow this exact witness.
    changed = {**payload, 'responseMode': 'receipt' if public_mode is None else 'state'}
    with pytest.raises(AppError, match='coverage'):
        await app.app_bridge('dispatch', {**changed, **envelope}, child['id'])
    assert retained_bytes(app) == before
    result = await app.app_bridge('dispatch', {**payload, **envelope}, child['id'])
    assert result['accepted'] and child['id'] in app._state['pinnedSessionIds']
    assert 'view' not in result['state']


async def test_work_bound_settings_catalog_read_has_no_mutation_or_settings_exemption(app):
    import copy
    from amplifier_web.service import AppError
    from amplifier_web.workspace_work_effects import recovery_read
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'settings-catalog')
    _, child = await assert_available_commission(app, owner, item, 'settings-catalog-commission')
    before = retained_bytes(app)
    clients, revision = copy.deepcopy(app.clients.records), app.state['revision']
    inputs = list(app.runtime.inputs)
    result = await app_effect(app, child, 'settings.connection.services', {}, 'catalog-uncovered')
    assert result['accepted']
    assert result['result']['kind'] == 'supported-services'
    assert result['result']['savedConnections'] is False
    assert retained_bytes(app) == before
    assert app.clients.records == clients and app.state['revision'] == revision
    assert app.runtime.inputs == inputs
    for action in ('settings.open', 'settings.close', 'settings.connection.start', 'settings.connection.select'):
        assert not recovery_read('app_control', {'operation': 'dispatch', 'args': {'action': action}})
    # Satisfy the independent navigation-client prerequisite so this negative
    # reaches the Work guard, rather than proving only that no browser exists.
    app.clients.attach('work-settings')
    with app.clients.bind('work-settings'):
        await app.dispatch('session.select', {'id': child['id']})
        queue = app.subscribe()
    try:
        before = retained_bytes(app)
        clients, revision = copy.deepcopy(app.clients.records), app.state['revision']
        inputs = list(app.runtime.inputs)
        with pytest.raises(AppError, match='originating-call coverage'):
            await app_effect(app, child, 'settings.connection.start',
                             {'clientId': 'work-settings'}, 'settings-uncovered')
        assert retained_bytes(app) == before and app.clients.records == clients
        assert app.state['revision'] == revision and app.runtime.inputs == inputs
    finally:
        app.unsubscribe(queue)


@pytest.mark.parametrize('change', [False, True])
async def test_peer_notify_rechecks_after_real_history_await(app, monkeypatch, change):
    from amplifier_web.service import AppError
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'await-effect')
    _, child = await assert_available_commission(app, owner, item, 'await-effect-commission')
    required = (await current_work(app, child))['required']
    args = {'sessionId': owner['id'], 'text': 'Retained notification.', 'mode': 'notify'}
    command = 'await-notification'
    witness = app_witness(child, required, 'conversation.send', args, command)
    reached, release = asyncio.Event(), asyncio.Event()
    original = app.history.ensure_loaded

    async def held(sid, *values, **options):
        if sid == owner['id']:
            reached.set()
            await release.wait()
        return await original(sid, *values, **options)

    monkeypatch.setattr(app.history, 'ensure_loaded', held)
    pending = asyncio.create_task(app_effect(app, child, 'conversation.send', args, command, witness))
    try:
        await asyncio.wait_for(reached.wait(), 3)
        monkeypatch.setattr(app.history, 'ensure_loaded', original)
        if change:
            current = (await read(app, owner, item['id']))['item']
            await revise(app, owner, current, 'await-effect-revision',
                         source=source(app, owner, 'New promise while notification waits.'),
                         constraints=['New promise before notification.'])
        before = retained_bytes(app)
    finally:
        release.set()
    if change:
        with pytest.raises(AppError, match='Work|coverage'):
            await pending
        assert retained_bytes(app) == before
        assert command not in retained_bytes(app)
    else:
        result = await pending
        assert result['accepted'] and result['delivery'] == 'notified'
        assert command in retained_bytes(app)


async def test_unqualified_deferred_effect_owner_refuses_before_admission(app):
    from amplifier_web.service import AppError
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'deferred-effect')
    _, child = await assert_available_commission(app, owner, item, 'deferred-effect-commission')
    required = (await current_work(app, child))['required']
    args = {'sessionId': owner['id'], 'text': 'Do not enqueue.', 'mode': 'queue'}
    witness = app_witness(child, required, 'coordination.send', args, 'deferred')
    before = retained_bytes(app)
    with pytest.raises(AppError, match='no qualified final effect owner'):
        await app_effect(app, child, 'coordination.send', args, 'deferred', witness)
    assert retained_bytes(app) == before


async def test_ordinary_child_tool_keeps_existing_policy_without_work_authority(app):
    owner = app.state['sessions'][0]
    await generation(app, owner, 'ordinary-child-generation', ['ordinary-input'])
    args = tool_args()
    result = await app.app_bridge('work.effect.check', {
        **args, **transport(owner, principal='delegated-runtime')}, owner['id'])
    assert result['applicable'] is False and result['allowed'] and result['effectAuthorized'] is False
    pinned = await app.app_bridge('dispatch', {
        'action': 'session.pin', 'args': {'id': owner['id'], 'pinned': True},
        'id': 'ordinary-child-pin', **transport(owner, principal='delegated-runtime')}, owner['id'])
    assert pinned['accepted'] and owner['id'] in app._state['pinnedSessionIds']


async def test_bound_work_keeps_question_reads_and_refuses_self_notify_input(app):
    from amplifier_web.service import AppError
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'safe-questions')
    _, child = await assert_available_commission(app, owner, item, 'safe-question-commission')
    read_result = await app_effect(app, child, 'question.list', {'sessionId': child['id']}, 'question-list')
    assert read_result['accepted']
    required = (await current_work(app, child))['required']
    args = {'sessionId': child['id'], 'text': 'Do not enqueue.', 'mode': 'notify'}
    witness = app_witness(child, required, 'conversation.send', args, 'self-notify')
    before, inputs = retained_bytes(app), list(app.runtime.inputs)
    with pytest.raises(AppError, match='no qualified final effect owner'):
        await app_effect(app, child, 'conversation.send', args, 'self-notify', witness)
    assert retained_bytes(app) == before and app.runtime.inputs == inputs


async def test_work_bound_child_can_read_but_cannot_borrow_root_effect_witness(app):
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'child-read-authority')
    _, child = await assert_available_commission(app, owner, item, 'child-read-commission')
    required = (await current_work(app, child))['required']; args = tool_args()
    witness = trusted_fixture(child, required, args)
    envelope = {**transport(child, principal='delegated-runtime'), '_workOrigin': witness}
    result = await app.app_bridge('work.effect.check', {**args, **envelope}, child['id'])
    assert not result['allowed'] and result['effectAuthorized'] is False
    read_args = {'toolName': 'read_file', 'toolInput': {'file_path': 'context.txt'}, 'toolCallId': 'read'}
    result = await app.app_bridge('work.effect.check', {**read_args, **envelope}, child['id'])
    assert result['allowed'] and result['effectAuthorized'] is False


@pytest.mark.parametrize('fault', ['none', 'uncovered', 'changed_args', 'host_stop', 'promise'])
@pytest.mark.parametrize('target', ['tool', 'app_control'])
async def test_real_delivery_worker_and_service_join_at_effect(app, fault, target):
    """Real read/fit/admission/origin/dispatch/service pipeline; synthetic provider."""
    from types import SimpleNamespace
    from amplifier_core import ToolResult
    from amplifier_core.message_models import ToolCall
    from amplifier_web.runtime_worker import Worker
    from test_coordination_delivery import installed_work_adapter
    owner = app.state['sessions'][0]
    adapter, child, required = await installed_work_adapter(app)
    c = adapter.coordinator
    c.cancellation.is_cancelled = False
    worker = Worker()
    worker.session = SimpleNamespace(coordinator=c)
    worker.runtime = SimpleNamespace(generation={'id': required['generationId'],
        'input_ids': list(required['inputIds'])}, closed=False, stop_requested=False)
    worker.activation_gate = SimpleNamespace(current_valid=True)
    actual_bridge = worker.app_access_bridge(c)
    async def host(operation, arguments):
        return await app.app_bridge(operation, arguments, child['id'])
    worker.bridge = host
    adapter.dispatch_bridge = actual_bridge
    adapter.delivery.begin_work.__self__.origin_scope = c.get_capability('web.work_origin_scope')
    if fault != 'uncovered':
        await adapter.fill(required)
    effects = []
    class Probe:
        name = 'write_file'
        async def execute(self, value):
            effects.append(value)
            return ToolResult(success=True, output='Synthetic recorded effect.')
    adapter.tools['write_file'] = Probe()
    c.get_capability('web.work_guard_tools')()
    arguments = ({'operation': 'dispatch', 'args': {'action': 'session.pin',
        'args': {'id': child['id'], 'pinned': True}, 'id': 'joined-pin'}}
        if target == 'app_control' else {'path': 'owned', 'content': 'exact'})
    name = 'app_control' if target == 'app_control' else 'write_file'
    class Provider:
        async def complete(self, value, **options):
            return SimpleNamespace(model_dump=lambda: {'content': [{
                'type': 'tool_call', 'id': 'joined-call', 'name': name, 'input': arguments}]})
    await adapter.capabilities['web.provider_transform'](Provider()).complete(adapter.request())
    if fault == 'host_stop':
        await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id='joined-stop')
    elif fault == 'promise':
        work = (await app.dispatch('workspace.work.context', {'sessionId': owner['id']}))['result']['items'][0]
        current = (await read(app, owner, work['id']))['item']
        await revise(app, owner, current, 'joined-promise',
                     source=source(app, owner, 'New current condition.'), constraints=['New condition.'])
    if fault == 'changed_args':
        arguments = {**arguments, 'unexpected': True}
    call = ToolCall(id='joined-call', name=name, arguments=arguments)
    before = retained_bytes(app)
    recorded_results = []
    async def observe_post(event, data):
        recorded_results.append(data.get('result'))
        return HookResult()
    from amplifier_core import HookResult
    adapter.hooks.register('tool:post', observe_post, name='observe-joined-result')
    _, _, result = await adapter.loop._execute_tool_only(call, adapter.tools, adapter.hooks, None, c)
    if fault == 'none':
        if target == 'tool':
            assert effects == [arguments]
        else:
            assert 'joined-pin' in retained_bytes(app) and child['id'] in app._state['pinnedSessionIds']
        assert adapter.admissions
    else:
        assert effects == [] and 'joined-pin' not in retained_bytes(app)
        assert retained_bytes(app) == before
        assert result and recorded_results
        tool_res = recorded_results[-1]
        assert tool_res['success'] is False
        error = tool_res['error']
        if target == 'tool':
            expected_code = 'work_execution_scope_invalid' if fault == 'host_stop' else 'work_coverage_unavailable'
            assert error['code'] == expected_code
            assert error['message'] != 'Current Work requirements or host execution scope are unavailable.'
            if fault == 'host_stop':
                assert 'stopped' in error['message'].lower()
            elif fault == 'changed_args':
                assert 'Originating call scope' in error['message']
            elif fault == 'uncovered':
                assert 'required-content coverage' in error['message']
            elif fault == 'promise':
                assert 'input lineage' in error['message']
        else:
            if fault == 'host_stop':
                assert 'stopped' in error['message'].lower()
            elif fault == 'uncovered':
                assert 'required-content coverage' in error['message']


async def test_work_precondition_denials_preserve_codes_and_sanitize_errors(app, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from amplifier_core import ToolResult
    from amplifier_web.app_guidance import install_app_access
    from amplifier_web.errors import AppError

    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'refusal-codes')
    _, child = await assert_available_commission(app, owner, item, 'refusal-codes-commission')
    required = (await current_work(app, child))['required']
    args = tool_args()

    # Missing coverage -> work_coverage_unavailable with truthful reason.
    uncovered = await check(app, child, args)
    assert uncovered['allowed'] is False and uncovered['effectAuthorized'] is False
    assert uncovered['code'] == 'work_coverage_unavailable'
    assert 'originating-call coverage' in uncovered['reason']

    # Wrong principal -> work_execution_scope_invalid with truthful reason bounded cleanly (no mid-word slice).
    wrong_principal = await app.app_bridge('work.effect.check', {
        **args, **transport(child, principal='delegated-runtime')}, child['id'])
    assert wrong_principal['allowed'] is False
    assert wrong_principal['code'] == 'work_execution_scope_invalid'
    assert 'root-only' in wrong_principal['reason'].lower() and 'child cannot borrow' in wrong_principal['reason'].lower()
    assert len(wrong_principal['reason']) <= 300
    assert wrong_principal['reason'].endswith('…') and not wrong_principal['reason'].endswith('whil…')

    # Non-AppError exception inside required() and association() must not leak raw exception details.
    original_sources = app.work_invocation.sources
    monkeypatch.setattr(app.work_invocation, 'sources', lambda *a, **k: (_ for _ in ()).throw(ValueError('secret-internal-source:/private')))
    sanitized = await check(app, child, args)
    monkeypatch.setattr(app.work_invocation, 'sources', original_sources)
    assert sanitized['allowed'] is False
    assert sanitized['code'] == 'work_coverage_unavailable'
    assert 'secret-internal-source' not in (sanitized.get('reason') or '')

    original_association = app.work_invocation.association
    monkeypatch.setattr(app.work_invocation, 'association', lambda *a, **k: (_ for _ in ()).throw(ValueError('secret-lineage:/private')))
    header = (await current_work(app, child))['required']
    monkeypatch.setattr(app.work_invocation, 'association', original_association)
    assert header['status'] == 'unavailable'
    assert header['coverage']['unsupportedInputs']
    assert all('secret-lineage' not in row['reason'] for row in header['coverage']['unsupportedInputs'])
    assert all(row['reason'] == 'Input lineage is unavailable.' for row in header['coverage']['unsupportedInputs'])

    # Host stop -> work_execution_scope_invalid in both check() and guard().
    witness = trusted_fixture(child, required, args)
    await app.dispatch('conversation.stop', {'sessionId': child['id']}, command_id='refusal-codes-stop')
    stopped = await check(app, child, args, witness)
    assert stopped['allowed'] is False
    assert stopped['code'] == 'work_execution_scope_invalid'
    assert 'stopped' in stopped['reason'].lower()

    with pytest.raises(AppError) as caught:
        await app_effect(app, child, 'session.pin', {'id': child['id'], 'pinned': True}, 'stopped-pin')
    assert caught.value.code == 'work_execution_scope_invalid'
    assert 'stopped' in str(caught.value).lower()

    # guard() calling root change -> work_execution_scope_invalid.
    from amplifier_web.workspace_work_effects import APP_EFFECT, guard
    token = APP_EFFECT.set({'sessionId': owner['id'], 'toolName': 'app_control', 'toolInput': {}, 'toolCallId': 'root-change'})
    try:
        with pytest.raises(AppError) as root_changed:
            guard(app, 'session.pin', {'id': child['id'], 'pinned': True}, 'agent', child['id'])
    finally:
        APP_EFFECT.reset(token)
    assert root_changed.value.code == 'work_execution_scope_invalid'
    assert 'calling root changed' in str(root_changed.value).lower()

    # Full-access stale generation & post-Stop must propagate work_execution_scope_invalid (never collapse).
    item_full = await prepared_work(app, owner, 'refusal-codes-full')
    _, full_child = await assert_available_commission(app, owner, item_full, 'refusal-codes-full-commission')
    current_access = await app.dispatch('access.get', {'sessionId': full_child['id']}, command_id='refusal-full-get')
    await app.dispatch('access.set', {
        'sessionId': full_child['id'], 'scope': 'session', 'mode': 'full',
        'expectedRevision': current_access['result']['revision'],
    }, command_id='refusal-full-set')

    stale_gen = await app.app_bridge('work.effect.check', {
        **args, **transport(full_child, generation_id='stale-gen-id')}, full_child['id'])
    assert stale_gen['allowed'] is False and stale_gen['effectAuthorized'] is False
    assert stale_gen['code'] == 'work_execution_scope_invalid'
    assert 'transport-bound root generation' in stale_gen['reason']

    await app.dispatch('conversation.stop', {'sessionId': full_child['id']}, command_id='refusal-full-stop')
    stopped_full = await app.app_bridge('work.effect.check', {
        **args, **transport(full_child)}, full_child['id'])
    assert stopped_full['allowed'] is False and stopped_full['effectAuthorized'] is False
    assert stopped_full['code'] == 'work_execution_scope_invalid'
    assert 'crossed Stop' in stopped_full['reason']

    with pytest.raises(AppError) as caught_full:
        await app_effect(app, full_child, 'session.pin', {'id': full_child['id'], 'pinned': True}, 'stopped-full-pin')
    assert caught_full.value.code == 'work_execution_scope_invalid'
    assert 'crossed Stop' in str(caught_full.value)

    # WorkCheckedTool falls back safely on unknown codes and blank/missing reasons.
    caps, tools = {}, {}
    class Probe:
        name = 'probe'
        async def execute(self, value):
            return ToolResult(success=True, output='ran')
    tools['probe'] = Probe()
    c = SimpleNamespace(
        session_id='refusal-wrapper',
        get=lambda kind: tools if kind == 'tools' else None,
        get_capability=caps.get,
        register_capability=caps.__setitem__,
        hooks=SimpleNamespace(register=lambda *a, **k: None),
        mount=AsyncMock(side_effect=lambda kind, tool, name=None: tools.__setitem__(name or tool.name, tool)),
    )
    responses = [
        {'allowed': False, 'code': 'work_coverage_unavailable', 'reason': 'No authenticated originating-call coverage.'},
        {'allowed': False, 'code': 'work_execution_scope_invalid', 'reason': '   '},
        {'allowed': False, 'code': 'unexpected_code', 'reason': 'Unknown host refusal.'},
        {'allowed': False, 'checkFailure': 'timeout', 'reason': 'private timeout detail'},
    ]
    c.register_capability('web.work_effect_check', AsyncMock(side_effect=responses))
    await install_app_access(c, AsyncMock(return_value={}), execution_role='root')

    r1 = await tools['probe'].execute({})
    assert r1.error == {'code': 'work_coverage_unavailable', 'message': 'No authenticated originating-call coverage.'}
    r2 = await tools['probe'].execute({})
    assert r2.error['code'] == 'work_execution_scope_invalid'
    assert 'execution scope' in r2.error['message'] and 'The tool was not run.' in r2.error['message']
    r3 = await tools['probe'].execute({})
    assert r3.error == {'code': 'work_precondition_unavailable', 'message': 'Unknown host refusal.'}
    r4 = await tools['probe'].execute({})
    assert r4.error['code'] == 'work_check_timeout'
    assert 'private timeout detail' not in r4.error['message'] and 'The tool was not run.' in r4.error['message']


async def test_safe_tools_invariants_and_gated_tool_refusals(app):
    from amplifier_web.workspace_work_effects import SAFE_TOOLS, recovery_read

    assert SAFE_TOOLS == frozenset({'read_file', 'grep', 'glob'})
    for name in ('read_file', 'grep', 'glob'):
        assert recovery_read(name, {})

    # todo, session_transcript, load_skill (including metadata discovery), file writes,
    # shell checks, network, delegation, and workflow tools all remain Work-gated.
    for blocked_name, blocked_input in (
        ('todo', {'action': 'list'}),
        ('todo', {'action': 'create', 'todos': []}),
        ('session_transcript', {'max_messages': 10}),
        ('load_skill', {'list': True}),
        ('load_skill', {'search': 'coordinate-work'}),
        ('load_skill', {'info': 'unified-app'}),
        ('load_skill', {'skill_name': 'coordinate-work'}),
        ('load_skill', {'source': 'https://example.invalid/skills.git'}),
        ('write_file', {'file_path': 'note.txt', 'content': 'hello'}),
        ('edit_file', {}),
        ('apply_patch', {}),
        ('bash', {'command': 'docker ps'}),
        ('tool_exec', {}),
        ('web_search', {}),
        ('web_fetch', {'url': 'https://example.invalid'}),
        ('delegate', {}),
        ('task', {}),
        ('recipes', {'operation': 'list'}),
        ('mode', {'operation': 'set', 'name': 'plan'}),
        ('list_dir', {}),
        ('read_transcript', {}),
        ('image_generate', {}),
        ('mcp_custom', {}),
    ):
        assert not recovery_read(blocked_name, blocked_input)

    # End-to-end check() under active Work: SAFE_TOOLS remain allowed without coverage,
    # while gated tools (including scoped bash #2565, task-local write_file #2546,
    # todo, session_transcript, and load_skill) are refused with structured codes/reasons.
    owner = app.state['sessions'][0]
    item = await prepared_work(app, owner, 'safe-tools-e2e')
    _, child = await assert_available_commission(app, owner, item, 'safe-tools-e2e-commission')

    for idx, name in enumerate(('read_file', 'grep', 'glob')):
        allowed = await check(app, child, {'toolName': name, 'toolInput': {}, 'toolCallId': f'safe-{name}-{idx}'})
        assert allowed['allowed'] is True and allowed['effectAuthorized'] is False

    for idx, (name, tool_input) in enumerate((
        ('bash', {'command': 'docker ps --filter name=test'}),
        ('write_file', {'file_path': 'task-local/notes.md', 'content': 'saved'}),
        ('todo', {'action': 'create', 'todos': [{'content': 'Step 1', 'activeForm': 'Doing step 1', 'status': 'in_progress'}]}),
        ('session_transcript', {'max_messages': 10}),
        ('load_skill', {'list': True}),
        ('load_skill', {'search': 'coordinate-work'}),
        ('load_skill', {'info': 'unified-app'}),
        ('load_skill', {'skill_name': 'coordinate-work'}),
        ('web_fetch', {'url': 'https://example.invalid'}),
        ('recipes', {'operation': 'list'}),
        ('mode', {'operation': 'set', 'name': 'plan'}),
    )):
        denied = await check(app, child, {'toolName': name, 'toolInput': tool_input, 'toolCallId': f'blocked-{name}-{idx}'})
        assert denied['allowed'] is False and denied['effectAuthorized'] is False
        assert denied['code'] == 'work_coverage_unavailable'
        assert 'originating-call coverage' in denied['reason']

    # Stale native child is still refused even for SAFE_TOOLS.
    stale_child_envelope = {
        **transport(child, principal='stale-child'),
        '_childOrigin': {
            'schemaVersion': 1, 'rootSessionId': child['id'], 'runtimeSessionId': 'stale-child',
            'runId': 'old-run', 'generationId': 'old-gen', 'executionRevision': 0, 'interruptionRevision': 0,
        },
    }
    stale = await app.app_bridge('work.effect.check', {
        'toolName': 'read_file', 'toolInput': {'file_path': 'README.md'}, 'toolCallId': 'stale-read',
        **stale_child_envelope,
    }, child['id'])
    assert stale['allowed'] is False and stale['code'] == 'work_execution_scope_invalid'
    assert 'native child execution is no longer current' in stale['reason']


async def test_effect_check_non_json_argument_mutation_fails_closed():
    import asyncio
    from types import SimpleNamespace
    from amplifier_web.runtime_worker import Worker

    worker = Worker()
    worker.runtime = SimpleNamespace(generation={'id': 'gen-1', 'input_ids': ['in-1']}, closed=False, stop_requested=False)
    worker.activation_gate = SimpleNamespace(current_valid=True)
    caps = {}
    coordinator = SimpleNamespace(
        session_id='root-1',
        session_state={},
        cancellation=SimpleNamespace(is_cancelled=False),
        _tool_dispatch_contexts={},
        get_capability=caps.get,
        register_capability=caps.__setitem__,
    )
    payload = {'value': 'original'}

    async def bridge(op, data):
        assert op == 'work.effect.check'
        payload['value'] = object()
        return {'allowed': True, 'effectAuthorized': False}

    worker.bridge = bridge
    worker.session = SimpleNamespace(coordinator=coordinator)
    worker.app_access_bridge(coordinator)
    effect_check = coordinator.get_capability('web.work_effect_check')
    coordinator._tool_dispatch_contexts[asyncio.current_task()] = {'tool_call_id': 'call-1'}
    try:
        result = await effect_check('write_file', payload)
    finally:
        coordinator._tool_dispatch_contexts.pop(asyncio.current_task(), None)
    assert result['allowed'] is False and result['effectAuthorized'] is False
    assert result['code'] == 'work_execution_scope_invalid'
    assert 'Tool arguments changed' in result['reason']
