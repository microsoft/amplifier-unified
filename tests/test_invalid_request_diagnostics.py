"""Regression tests for issue #3273: actionable InvalidRequestError diagnostics and recovery."""
import copy
import json
from types import SimpleNamespace

import httpx2 as httpx
import openai
import anthropic
import pytest

from amplifier_core.llm_errors import (
    AccessDeniedError,
    AuthenticationError,
    ContentFilterError,
    InvalidRequestError,
    LLMError,
    LLMTimeoutError,
    NotFoundError,
    ProviderUnavailableError,
    RateLimitError,
)
from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.feedback_diagnostics import failure_report
from amplifier_web.host.storage import SessionStore
from amplifier_web.invalid_request_diagnostics import (
    public_provider_failure,
    public_provider_metadata,
    sanitize_request_id,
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
                        request_id='req_01openai123456', wrapped_body=True):
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    payload = {'message': message, 'type': error_type, 'param': param, 'code': code}
    body = {'error': payload} if wrapped_body else payload
    resp = httpx.Response(status, request=req, headers={'x-request-id': request_id}, json=body)
    sdk_error = openai.BadRequestError(f'Error code: {status} - {body}', response=resp, body=body)
    error = InvalidRequestError(f'Error code: {status} - {message}', provider='openai', status_code=status)
    error.__cause__ = sdk_error
    return error


def _anthropic_bad_request(*, message, status=400, request_id='req_01anth45678901'):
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
            request_id='req_01img012345678',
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
            'requestId': 'req_01img012345678',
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
            request_id='req_01actual123456',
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
        assert session['failure']['providerFailure']['requestId'] == 'req_01actual123456'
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


def test_secret_shaped_request_ids_are_omitted_and_provider_formats_accepted():
    for valid in (
        'req_011CPY92kL3mN4oP5qR6sT7u',
        'chatcmpl-9AbCdEfGhIjKlMnO',
        'resp_0123456789abcdef',
        '550e8400-e29b-41d4-a716-446655440000',
        'a1b2c3d4e5f67890a1b2c3d4e5f67890',
    ):
        assert sanitize_request_id(valid) == valid

    for bad in (
        PRIVATE_SECRET,
        'sk-live-1234567890abcdef',
        'sk-proj-abc1234567890def',
        'req_PRIVATE_SECRET',
        'req_short',
        'req_011CPY92kL3mN4oP5qR6sT7u\n',
        '', None, 123,
    ):
        assert sanitize_request_id(bad) is None
        assert public_provider_metadata({'requestId': bad}) is None

    # Local diagnostics and public_exception_chain must drop secret-shaped requestId values.
    for secret_id in (PRIVATE_SECRET, 'sk-live-1234567890abcdef'):
        error = _openai_bad_request(
            message="Invalid 'input[12].output.image_url'. Expected a base64-encoded data URL.",
            code='invalid_value',
            param='input[12].output.image_url',
            request_id=secret_id,
        )
        chain = exception_chain(error)
        assert 'requestId' not in chain[0]['providerFailure']
        assert secret_id not in json.dumps(chain)

        detail = exception_details(error)
        assert 'requestId' not in detail['providerFailure']
        assert secret_id not in json.dumps(detail)

        revalidated = public_exception_chain([{
            'errorType': 'InvalidRequestError',
            'frames': [],
            'providerFailure': {
                'code': 'invalid_image',
                'httpStatus': 400,
                'requestId': secret_id,
            },
        }])
        assert revalidated == [{
            'errorType': 'InvalidRequestError',
            'frames': [],
            'providerFailure': {'code': 'invalid_image', 'httpStatus': 400},
        }]
        assert secret_id not in json.dumps(revalidated)


@pytest.mark.parametrize('error', [
    pytest.param(ProviderUnavailableError('upstream unavailable', status_code=503), id='503-unavailable'),
    pytest.param(LLMTimeoutError('request timed out', status_code=504), id='504-timeout'),
    pytest.param(NotFoundError('endpoint not found', status_code=404), id='404-not-found'),
    pytest.param(AccessDeniedError('forbidden', status_code=403), id='403-access-denied'),
    pytest.param(AuthenticationError('bad credentials', status_code=401), id='401-auth'),
    pytest.param(RateLimitError('too many requests', status_code=429), id='429-rate-limit'),
    pytest.param(ContentFilterError('blocked by safety policy', status_code=400), id='400-content-filter'),
    pytest.param(LLMError('internal server error', status_code=500), id='500-llm-error'),
    pytest.param(RuntimeError('tool_use ids were found without tool_result blocks'), id='runtime-tool-use'),
    pytest.param(RuntimeError("Invalid 'input[3].content'"), id='runtime-input-index'),
])
def test_non_invalid_request_errors_are_never_misclassified_as_invalid_request(error):
    detail = failure_details(error)
    assert detail['category'] != 'invalid_request'
    assert detail['category'] == 'unknown'
    assert 'providerFailure' not in detail

    ex_detail = exception_details(error)
    assert ex_detail['category'] != 'invalid_request'
    assert ex_detail['category'] == 'unknown'


def test_generic_provider_error_dict_requires_400_or_422_for_invalid_request_fallback():
    assert failure_details({'msg': 'service down', 'status_code': 503}, 'ProviderError')['category'] == 'unknown'
    assert failure_details({'msg': 'missing', 'status_code': 404, 'code': 'model_not_found'}, 'ProviderError')['category'] == 'unknown'
    assert failure_details({'msg': 'policy', 'status_code': 400}, 'ContentFilterError')['category'] == 'unknown'

    valid = failure_details({'msg': "Invalid 'input[3].content'", 'status_code': 400}, 'ProviderError')
    assert valid['category'] == 'invalid_request'
    assert valid['code'] == 'history_payload_rejected'
    assert valid['providerFailure'] == {'httpStatus': 400, 'param': 'input[3].content'}


def test_certified_invalid_request_context_limit_is_not_preempted_by_provider_invalid_request():
    error = InvalidRequestError(
        "This model's maximum context length is 128000 tokens. However, your messages resulted in 150000 tokens.",
        provider='openai',
        status_code=400,
    )
    error.context_input_tokens = 150000
    detail = exception_details(error)
    assert detail['category'] == 'context_limit'
    assert detail.get('code') != 'provider_invalid_request'

    fields = ExecutionEvents._provider_error_fields(error)
    assert fields['failure']['category'] == 'context_limit'
    assert fields['rejectedInputTokens'] == 150000

    # Also verify when wrapped in openai.BadRequestError cause and ManagerTurnError.
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    body = {'error': {'message': 'maximum context length exceeded', 'type': 'invalid_request_error', 'param': 'messages', 'code': None}}
    resp = httpx.Response(400, request=req, headers={'x-request-id': 'req_01ctx123456789'}, json=body)
    cause = openai.BadRequestError(f'Error code: 400 - {body}', response=resp, body=body)
    wrapped_err = InvalidRequestError('Error code: 400 - bad request', provider='openai', status_code=400)
    wrapped_err.__cause__ = cause
    wrapped_err.context_input_tokens = 140000
    manager_err = ManagerTurnError(turn_failure(wrapped_err))
    manager_err.__cause__ = wrapped_err
    assert exception_details(wrapped_err)['category'] == 'context_limit'
    assert exception_details(manager_err)['category'] == 'context_limit'
    assert ExecutionEvents._provider_error_fields(wrapped_err)['rejectedInputTokens'] == 140000


@pytest.mark.parametrize('bad_code', [[], {}, None, 123, True])
def test_malformed_provider_failure_code_never_crashes_boundary_revalidation(bad_code):
    raw = {'code': bad_code}
    assert public_provider_failure(raw) is None
    chain = [{'errorType': 'InvalidRequestError', 'frames': [], 'providerFailure': raw}]
    assert public_exception_chain(chain) == [{'errorType': 'InvalidRequestError', 'frames': []}]
    session = {
        'id': 's-malformed',
        'failure': {
            'category': 'invalid_request',
            'errorType': 'InvalidRequestError',
            'code': 'provider_invalid_request',
            'stage': 'provider_request',
            'exceptionChain': chain,
            'providerFailure': raw,
        },
        'generations': [],
        'runtimeEvents': [],
    }
    report = failure_report(session)
    assert report['exceptionChain'] == [{'errorType': 'InvalidRequestError', 'frames': []}]


def test_computer_result_not_image_strips_tool_call_id_in_failure_report():
    chain_input = [{
        'errorType': 'InvalidRequestError',
        'frames': [],
        'providerFailure': {
            'code': 'computer_result_not_image',
            'toolCallId': 'call_private_123',
            'resultKind': 'text_or_invalid_image',
        },
    }]
    local_chain = public_exception_chain(chain_input)
    assert local_chain[0]['providerFailure'] == {
        'code': 'computer_result_not_image',
        'toolCallId': 'call_private_123',
        'resultKind': 'text_or_invalid_image',
    }
    session = {
        'id': 's-computer',
        'failure': {
            'category': 'computer_capture_stop',
            'code': 'computer_result_not_image',
            'errorType': 'InvalidRequestError',
            'stage': 'provider_request',
            'toolCallId': 'call_private_123',
            'resultKind': 'text_or_invalid_image',
            'exceptionChain': local_chain,
        },
        'generations': [],
        'runtimeEvents': [],
    }
    report = failure_report(session)
    assert report['category'] == 'computer_capture_stop'
    assert report['code'] == 'computer_result_not_image'
    assert report['exceptionChain'] == [{
        'errorType': 'InvalidRequestError',
        'frames': [],
        'providerFailure': {
            'code': 'computer_result_not_image',
            'resultKind': 'text_or_invalid_image',
        },
    }]
    dumped = json.dumps(report)
    assert 'toolCallId' not in dumped
    assert 'call_private_123' not in dumped


@pytest.mark.parametrize(('error_type', 'code'), [
    ('InvalidRequestError', 'media_binding_changed'),
    ('MediaBindingInvalidated', 'media_binding_changed'),
    ('FunctionCallTruncationError', 'function_call_truncated'),
])
def test_existing_provider_failure_codes_pass_through_all_boundaries(error_type, code):
    payload = {'code': code}
    assert public_provider_failure(payload) == payload
    assert public_provider_failure(payload, include_local_ids=False) == payload
    chain = [{'errorType': error_type, 'frames': [], 'providerFailure': payload}]
    assert public_exception_chain(chain) == chain
    session = {
        'id': f's-{code}',
        'failure': {
            'category': 'invalid_request',
            'code': code,
            'errorType': error_type,
            'stage': 'provider_request',
            'exceptionChain': chain,
        },
        'generations': [],
        'runtimeEvents': [],
    }
    report = failure_report(session)
    assert report['code'] == code
    assert report['exceptionChain'] == chain


def test_sanitize_request_param_rejects_unicode_digits():
    for non_ascii in (
        'messages.\u0664.content.0',
        'input[\u0664].content',
        'tools[\u0663].parameters',
        'input[\uff10].output',
    ):
        assert sanitize_request_param(non_ascii) is None
