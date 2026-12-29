"""Regression tests for issue #3273: actionable InvalidRequestError diagnostics and recovery."""
import copy
import json
from types import SimpleNamespace

import httpx2 as httpx
import openai
import anthropic
import pytest

from amplifier_core.llm_errors import InvalidRequestError
from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.feedback_diagnostics import failure_report
from amplifier_web.host.storage import SessionStore
from amplifier_web.invalid_request_diagnostics import (
    public_provider_failure,
    sanitize_request_param,
)
from amplifier_web.runtime import normalize_event
from amplifier_web.service import AppService
from amplifier_web.session_health import (
    exception_details,
    failure_details,
    generation_failure,
    inspect_session,
)
from amplifier_web.support_diagnostics import exception_chain, public_exception_chain


PRIVATE_SECRET = 'PRIVATE_USER_PROMPT_AND_KEY_sk-live-987654321'


def _openai_bad_request(*, message, code='invalid_value', param=None,
                        error_type='invalid_request_error', status=400,
                        request_id='req_openai_123', wrapped_body=True):
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    payload = {'message': message, 'type': error_type, 'param': param, 'code': code}
    body = {'error': payload} if wrapped_body else payload
    resp = httpx.Response(status, request=req, headers={'x-request-id': request_id}, json=body)
    sdk_error = openai.BadRequestError(f'Error code: {status} - {body}', response=resp, body=body)
    error = InvalidRequestError(f'Error code: {status} - {message}', provider='openai', status_code=status)
    error.__cause__ = sdk_error
    return error


def _anthropic_bad_request(*, message, status=400, request_id='req_anth_456'):
    req = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    body = {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': message}}
    resp = httpx.Response(status, request=req, headers={'request-id': request_id}, json=body)
    sdk_error = anthropic.BadRequestError(f'Error code: {status} - {body}', response=resp, body=body)
    error = InvalidRequestError(f'Error code: {status} - {message}', provider='anthropic', status_code=status)
    error.__cause__ = sdk_error
    return error


async def _run_provider_failure_turn(app, session, error):
    """Drive the real ExecutionEvents -> generation.failed -> terminalFailure -> runtime.error pipeline."""
    emitted = []
    events = ExecutionEvents(session['id'], emitted.append)
    start = {'type': 'generation.started', 'generation_id': 'g-1',
             'initial_input_id': 'i-1', 'input_ids': ['i-1'], 'observedAt': 1}
    events.lifecycle(start)
    events.lifecycle({'type': 'input.delivered', 'input_id': 'i-1'})
    await app.on_runtime_event(*normalize_event(start, session['id']))
    await app.on_runtime_event(*normalize_event({'type': 'input.delivered', 'input_id': 'i-1'}, session['id']))

    class Provider:
        def get_info(self):
            return SimpleNamespace(id='openai', defaults={'model': 'gpt-6.3-astra'})

        async def complete(self, request):
            raise error

    provider = events.instrument_provider(session['id'], Provider())
    with pytest.raises(InvalidRequestError):
        await provider.complete(SimpleNamespace(model='gpt-6.3-astra'))
    for event in emitted:
        await app.on_runtime_event(*normalize_event(event, session['id']))

    native = turn_failure(error)
    assert native['error_category'] == 'invalid_request'
    assert native['error_type'] == 'InvalidRequestError'
    await app.on_runtime_event(*normalize_event(
        {'type': 'generation.failed', 'generation_id': 'g-1', 'input_ids': ['i-1'], **native},
        session['id'],
    ))
    after_generation_failed = copy.deepcopy(session['failure'])

    wrapper = ManagerTurnError(native)
    wrapper.__cause__ = error
    await app.on_runtime_event(*normalize_event({
        'type': 'runtime.error',
        'terminalFailure': {
            'generationId': 'g-1',
            'inputIds': ['i-1'],
            'errorType': native['error_type'],
            'exceptionChain': exception_chain(wrapper),
        },
    }, session['id']))
    await app.on_runtime_event('runtime.error', {
        'sessionId': session['id'],
        'errorType': 'RuntimeError',
        'error': 'Manager turn failed; no automatic replay',
    })
    return after_generation_failed


@pytest.mark.parametrize('wrapped_body', [True, False])
async def test_openai_invalid_image_survives_generation_failed_and_enables_recovery(tmp_path, wrapped_body):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        app._message(session, 'user', 'Follow-up plain text', inputId='i-1')
        error = _openai_bad_request(
            message=f"Invalid 'input[86].output.image_url'. Expected a base64-encoded data URL. {PRIVATE_SECRET}",
            code='invalid_value',
            param='input[86].output.image_url',
            request_id='req_img_01',
            wrapped_body=wrapped_body,
        )
        after_gen = await _run_provider_failure_turn(app, session, error)
        assert after_gen['category'] == 'invalid_image'
        assert after_gen['code'] == 'invalid_image'

        failure = session['failure']
        assert failure['category'] == 'invalid_image'
        assert failure['code'] == 'invalid_image'
        assert failure['stage'] == 'provider_request'
        assert 'requestCallId' not in failure
        assert failure['providerFailure'] == {
            'httpStatus': 400,
            'apiCode': 'invalid_value',
            'apiType': 'invalid_request_error',
            'param': 'input[86].output.image_url',
            'requestId': 'req_img_01',
        }
        assert failure['nativeFailure'] == {
            'category': 'invalid_request',
            'errorType': 'InvalidRequestError',
            'stage': 'provider_request',
            'retryable': False,
        }
        assert "HTTP 400, code invalid_value, field 'input[86].output.image_url'" in failure['summary']
        assert 'recovery copy' in failure['guidance'].lower()
        assert "field 'input[86].output.image_url'" in session['error']

        inspected = (await app.dispatch('session.inspect', {'id': session['id']}))['result']
        assert inspected['canRecover'] is True
        assert inspected['failure'] == failure

        report = failure_report(session)
        assert report['category'] == 'invalid_image'
        assert report['code'] == 'invalid_image'
        assert report['providerFailure'] == {
            'httpStatus': 400,
            'apiCode': 'invalid_value',
            'apiType': 'invalid_request_error',
            'param': 'input[86].output.image_url',
        }
        assert 'requestId' not in json.dumps(report)
        assert PRIVATE_SECRET not in json.dumps([failure, session['error'], inspected, report])
    finally:
        await app.close()


@pytest.mark.parametrize('case', [
    pytest.param(
        dict(
            error_fn=lambda: _openai_bad_request(
                message=f'No tool output found for function call call_SECRET_999. {PRIVATE_SECRET}',
                code=None,
                param='input',
            ),
            expected_category='invalid_request',
            expected_code='tool_history_mismatch',
            expected_param='input',
            expect_recovery_guidance=True,
        ),
        id='openai-orphan-tool-call',
    ),
    pytest.param(
        dict(
            error_fn=lambda: _openai_bad_request(
                message=f"Invalid value for 'input[42].content[0].type': {PRIVATE_SECRET}",
                code='invalid_value',
                param='input[42].content[0].type',
            ),
            expected_category='invalid_request',
            expected_code='history_payload_rejected',
            expected_param='input[42].content[0].type',
            expect_recovery_guidance=True,
        ),
        id='openai-history-item-rejected',
    ),
    pytest.param(
        dict(
            error_fn=lambda: _openai_bad_request(
                message=f'Invalid schema for function my_private_tool: {PRIVATE_SECRET}',
                code='invalid_function_parameters',
                param='tools[3].parameters',
            ),
            expected_category='tool_configuration',
            expected_code='tool_configuration',
            expected_param='tools[3].parameters',
            expect_recovery_guidance=False,
        ),
        id='openai-tool-schema-rejected',
    ),
    pytest.param(
        dict(
            error_fn=lambda: _openai_bad_request(
                message=f"Unsupported parameter 'reasoning.effort' for model: {PRIVATE_SECRET}",
                code='unsupported_parameter',
                param='reasoning.effort',
            ),
            expected_category='invalid_request',
            expected_code='unsupported_parameter',
            expected_param='reasoning.effort',
            expect_recovery_guidance=False,
        ),
        id='openai-unsupported-parameter',
    ),
    pytest.param(
        dict(
            error_fn=lambda: InvalidRequestError(
                'Canonical response call is missing its real result; original history is preserved and no result was synthesized.',
                provider='openai',
                retryable=False,
            ),
            expected_category='invalid_request',
            expected_code='tool_history_mismatch',
            expected_param=None,
            expect_recovery_guidance=True,
        ),
        id='openai-preflight-canonical-missing-result',
    ),
    pytest.param(
        dict(
            error_fn=lambda: _anthropic_bad_request(
                message=f'messages.4.content.0: unexpected tool_use_id found in tool_result blocks ({PRIVATE_SECRET})',
            ),
            expected_category='invalid_request',
            expected_code='tool_history_mismatch',
            expected_param='messages.4.content.0',
            expect_recovery_guidance=True,
        ),
        id='anthropic-orphan-tool-result',
    ),
])
async def test_invalid_request_causes_surface_sanitized_diagnostics_and_guidance(tmp_path, case):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        app._message(session, 'user', 'Follow-up plain text', inputId='i-1')
        await _run_provider_failure_turn(app, session, case['error_fn']())
        failure = session['failure']
        assert failure['category'] == case['expected_category']
        assert failure['code'] == case['expected_code']
        assert failure['stage'] == 'provider_request'
        if case['expected_param'] is not None:
            assert failure['providerFailure']['param'] == case['expected_param']
            assert f"field '{case['expected_param']}'" in failure['summary']
        assert ('recovery copy' in failure['guidance'].lower()) is case['expect_recovery_guidance']
        report = failure_report(session)
        assert report['code'] == case['expected_code']
        assert 'requestId' not in json.dumps(report)
        assert PRIVATE_SECRET not in json.dumps([failure, session['error'], report])
        assert 'call_SECRET_999' not in json.dumps([failure, session['error'], report])
        assert 'my_private_tool' not in json.dumps([failure, session['error'], report])
    finally:
        await app.close()


def test_param_and_provider_failure_sanitization_rejects_untrusted_values():
    assert sanitize_request_param('input[86].output.image_url') == 'input[86].output.image_url'
    assert sanitize_request_param('messages.4.content.0') == 'messages.4.content.0'
    assert sanitize_request_param('tools[3].parameters') == 'tools[3].parameters'
    assert sanitize_request_param('reasoning.effort') == 'reasoning.effort'
    assert sanitize_request_param('input') == 'input'
    assert sanitize_request_param('input', require_structured=True) is None

    for bad in (
        '', None, 123,
        'tools.my_private_mcp_tool',
        'input[0].secret_key',
        'secret_root.content',
        'input[0].' + '.'.join(['content'] * 10),
        'input[0]; drop table',
        'input[0]\nsecret',
        f'input[0].{PRIVATE_SECRET}',
    ):
        assert sanitize_request_param(bad) is None

    # Uncertified third-party InvalidRequestError class cannot forge providerFailure.
    forged_cls = type('InvalidRequestError', (Exception,), {})
    forged = forged_cls(f"Invalid 'input[0].output.image_url' {PRIVATE_SECRET}")
    forged.status_code = 400
    chain = exception_chain(forged)
    assert 'providerFailure' not in chain[0]

    # Boundary revalidation strips unknown/private fields and blocks wrong errorType.
    adversarial = [{
        'errorType': 'InvalidRequestError',
        'frames': [],
        'providerFailure': {
            'code': 'history_payload_rejected',
            'httpStatus': True,
            'apiCode': PRIVATE_SECRET,
            'apiType': PRIVATE_SECRET,
            'param': f'tools.{PRIVATE_SECRET}',
            'requestId': 'bad\nsecret',
            'message': PRIVATE_SECRET,
        },
    }]
    safe = public_exception_chain(adversarial)
    assert safe == [{'errorType': 'InvalidRequestError', 'frames': [],
                     'providerFailure': {'code': 'history_payload_rejected'}}]
    assert PRIVATE_SECRET not in json.dumps(safe)

    assert public_provider_failure({'code': 'function_call_truncated', 'httpStatus': 400}) is None
    assert public_provider_failure({'code': PRIVATE_SECRET}) is None
    assert public_exception_chain([{
        'errorType': 'ValueError',
        'frames': [],
        'providerFailure': {'code': 'invalid_image', 'httpStatus': 400},
    }]) == [{'errorType': 'ValueError', 'frames': []}]


async def test_terminal_invalid_request_supersedes_earlier_handled_provider_call(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        app._message(session, 'user', 'Follow-up', inputId='i-1')
        earlier = _openai_bad_request(
            message='Unsupported parameter reasoning.effort',
            code='unsupported_parameter',
            param='reasoning.effort',
        )
        await app.on_runtime_event(*normalize_event(
            {'type': 'generation.started', 'generation_id': 'g-1', 'initial_input_id': 'i-1', 'input_ids': ['i-1']},
            session['id'],
        ))
        await app.on_runtime_event(*normalize_event(
            {'type': 'input.delivered', 'input_id': 'i-1'},
            session['id'],
        ))
        await app.on_runtime_event('execution.event', {
            'sessionId': session['id'], 'rootSessionId': session['id'],
            'id': 'earlier-call', 'turnId': 'i-1', 'generationId': 'g-1',
            'kind': 'llm', 'phase': 'error', 'endedAt': 100,
            'failure': exception_details(earlier),
        })
        actual = _openai_bad_request(
            message="Invalid 'input[12].output.image_url'. Expected a base64-encoded data URL.",
            code='invalid_value',
            param='input[12].output.image_url',
            request_id='req_actual',
        )
        native = turn_failure(actual)
        await app.on_runtime_event(*normalize_event(
            {'type': 'generation.failed', 'generation_id': 'g-1', 'input_ids': ['i-1'], **native},
            session['id'],
        ))
        terminal_at = session['generations'][-1]['at']
        wrapper = ManagerTurnError(native)
        wrapper.__cause__ = actual
        await app.on_runtime_event(*normalize_event({
            'type': 'runtime.error',
            'terminalFailure': {
                'generationId': 'g-1',
                'inputIds': ['i-1'],
                'errorType': native['error_type'],
                'exceptionChain': exception_chain(wrapper),
            },
        }, session['id']))
        assert session['failure']['category'] == 'invalid_image'
        assert session['failure']['providerFailure']['param'] == 'input[12].output.image_url'
        assert session['failure']['providerFailure']['requestId'] == 'req_actual'
        assert session['failure']['recordedAt'] == terminal_at
        assert 'requestCallId' not in session['failure']
    finally:
        await app.close()


async def test_inspect_session_enriches_legacy_unexplained_invalid_request_from_event_tail(tmp_path):
    app = AppService(tmp_path, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        source = app._session()
        source.update(
            status='error',
            error='The provider could not accept the request format.',
            errorAt=110,
            failure={
                **generation_failure({
                    'error_category': 'invalid_request',
                    'error_type': 'InvalidRequestError',
                    'error_stage': 'provider_request',
                }),
                'generationId': 'g-legacy',
                'inputIds': ['i-legacy'],
                'recordedAt': 110,
            },
            generations=[{'event': 'generation.started', 'generation_id': 'g-legacy', 'at': 100}],
        )
        folder = SessionStore.for_app(tmp_path, tmp_path).directory(source['id']) / 'context-intelligence'
        folder.mkdir(parents=True, exist_ok=True)
        event = {
            'event': 'provider:error',
            'timestamp': 105,
            'data': {
                'session_id': source['id'],
                'status_code': 400,
                'error': {
                    'type': 'InvalidRequestError',
                    'msg': f"No tool output found for function call call_abc. {PRIVATE_SECRET}",
                    'param': 'input',
                },
            },
        }
        (folder / 'events.jsonl').write_text(json.dumps(event))
        report = inspect_session(tmp_path, source)
        assert report['failure']['category'] == 'invalid_request'
        assert report['failure']['code'] == 'tool_history_mismatch'
        assert report['failure']['providerFailure'] == {'httpStatus': 400, 'param': 'input'}
        assert report['failure']['source'] == 'saved_provider_event'
        assert report['canRecover'] is True
        assert 'recovery copy' in report['failure']['guidance'].lower()
        assert PRIVATE_SECRET not in json.dumps(report)

        # An unrelated rate-limit event must not replace an invalid_request diagnosis.
        event['data']['error'] = {'type': 'RateLimitError', 'msg': 'rate limit exceeded'}
        (folder / 'events.jsonl').write_text(json.dumps(event))
        unrelated = inspect_session(tmp_path, source)
        assert unrelated['failure'] == source['failure']
    finally:
        await app.close()


def test_generic_invalid_request_guidance_mentions_safe_recovery_copy():
    result = generation_failure({
        'error_category': 'invalid_request',
        'error_stage': 'provider_request',
        'error_type': 'InvalidRequestError',
    })
    assert result['category'] == 'invalid_request'
    assert 'recovery copy' in result['guidance'].lower()
    assert 'nothing is replayed' in result['guidance'].lower()
    assert result['replayed'] is False and result['retryable'] is False


def test_failure_details_classifies_plain_invalid_request_dict():
    detail = failure_details(
        {'type': 'InvalidRequestError', 'msg': f'No tool output found for function call call_1 {PRIVATE_SECRET}',
         'status_code': 400},
        'InvalidRequestError',
    )
    assert detail['category'] == 'invalid_request'
    assert detail['code'] == 'tool_history_mismatch'
    assert detail['providerFailure'] == {'httpStatus': 400}
    assert PRIVATE_SECRET not in json.dumps(detail)


async def test_recovery_copy_drops_native_tool_and_image_payloads_after_invalid_request(tmp_path):
    from test_service import Runtime
    runtime = Runtime()
    app = AppService(tmp_path, workspace=tmp_path, runtime=runtime)
    try:
        await app.dispatch('session.create', {})
        source = app._session()
        app._message(source, 'user', 'Initial request', inputId='i-0')
        app._message(source, 'assistant', 'Ran tool')
        app._message(source, 'user', 'Plain follow-up', inputId='i-1')
        source['composerImageReferences'] = True
        store = SessionStore.for_app(tmp_path, tmp_path)
        transcript = [
            {'role': 'user', 'content': [{'type': 'text', 'text': 'Initial request'},
                                         {'type': 'image', 'source': {'type': 'base64', 'data': 'corrupted'}}],
             'metadata': {'amplifier_input': {'id': 'i-0'}, 'experimental.media.v1': {'refs': [{'sha256': 'abc'}]}}},
            {'role': 'assistant', 'content': 'Ran tool',
             'tool_calls': [{'id': 'call_orphan', 'name': 'bash', 'arguments': {'command': 'ls'}}],
             'metadata': {'openai:output_items': [{'type': 'function_call', 'call_id': 'call_orphan', 'name': 'bash'}]}},
            {'role': 'user', 'content': 'Plain follow-up', 'metadata': {'amplifier_input': {'id': 'i-1'}}},
        ]
        store.save(source['id'], transcript, {}, preserve_system=True)
        error = _openai_bad_request(
            message="No tool output found for function call call_orphan.",
            code=None,
            param='input',
        )
        await _run_provider_failure_turn(app, source, error)
        assert source['status'] == 'error'
        assert source['failure']['code'] == 'tool_history_mismatch'

        original_bytes = (store.directory(source['id']) / 'transcript.jsonl').read_bytes()
        receipt = await app.dispatch('session.recover', {'id': source['id']}, command_id='recover-3273')
        assert receipt['accepted'] is True
        recovered = app._session()
        assert recovered['id'] != source['id']
        assert recovered['status'] == 'idle'
        assert recovered['recovery']['sourceSessionId'] == source['id']
        saved, metadata = store.load(recovered['id'])
        assert metadata['recovery']['work_replayed'] is False
        dumped = json.dumps(saved)
        assert 'openai:output_items' not in dumped
        assert 'experimental.media.v1' not in dumped
        assert '"type": "image"' not in dumped
        assert 'Plain follow-up' in dumped
        assert all(row['role'] in {'user', 'assistant'} and not row.get('tool_calls') for row in saved)
        assert (store.directory(source['id']) / 'transcript.jsonl').read_bytes() == original_bytes
        assert runtime.sent == []
    finally:
        await app.close()
