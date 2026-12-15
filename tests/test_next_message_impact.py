from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from amplifier_core.llm_errors import ContextLengthError
from amplifier_web.context_continuity import ContextContinuity
from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.next_message_impact import (
    LARGE_INPUT,
    MODEL_SCOPE,
    TOOLS_PREFIX,
    capture_basis,
    context_limit_summary,
    context_summary,
    impact,
    observation,
)
from amplifier_web.runtime import normalize_event
from amplifier_web.service import AppService

CHOICES = [{'id': alias, 'provider': family, 'promptCacheTraits': [MODEL_SCOPE, TOOLS_PREFIX]}
           for alias, family in [('work', 'openai'), ('alias', 'openai'), ('claude', 'anthropic')]]


def test_large_completed_request_shares_only_known_cache_scope():
    raw = object()
    coordinator = SimpleNamespace(get=lambda key: {'work': raw}, get_capability=lambda key: None)
    basis = capture_basis(coordinator, raw, {'capabilities': [MODEL_SCOPE, TOOLS_PREFIX]}, 'sol')
    receipt = {'model': 'sol', 'provider': 'openai', 'usage': {'inputTokens': LARGE_INPUT}, 'promptCostBasis': basis}
    assert impact(observation(receipt), CHOICES) == {
        'source': {'instance': 'work', 'model': 'sol'}, 'inputTokens': LARGE_INPUT,
        'coldConnections': ['claude'], 'coldModels': True, 'toolChangesInvalidatePrefix': True}
    assert impact(observation({**receipt, 'usage': {'inputTokens': 11}}), CHOICES) is None
    assert impact(observation({**receipt, 'promptCostBasis': {}}), CHOICES) is None  # ambiguous archived account


def test_portable_history_notice_is_specific_to_independent_vendor():
    receipt = {'model': 'sol', 'provider': 'openai', 'usage': {'inputTokens': 230},
               'promptCostBasis': {'instance': 'work', 'traits': [MODEL_SCOPE], 'portableHistoryTokens': 90000}}
    assert impact(observation(receipt), CHOICES) == {'source': {'instance': 'work', 'model': 'sol'}, 'inputTokens': 230,
                                        'portableHistoryTokens': 90000, 'coldConnections': ['claude']}
    assert impact(observation(receipt), CHOICES[:2]) is None


def test_history_measurement_bound_to_installed_native_only_checkpoint():
    identity = {'provider': 'work', 'model': 'sol'}
    record = {'state': 'committed', 'installedCandidate': 'sha', 'verification': {'before': 90000}}
    summary = {'kind': 'native', 'message': {'metadata': {}}}
    c = SimpleNamespace(_accepted_record={'summary': summary, 'identity': identity, 'sha256': 'sha'},
                        _journal={'current': 'a', 'attempts': {'a': record}})
    assert ContextContinuity.native_history_input(c, 'work', 'sol') == 90000
    assert ContextContinuity.native_history_input(c, 'work', 'astra') is None
    record['installedCandidate'] = 'earlier'
    assert ContextContinuity.native_history_input(c, 'work', 'sol') is None
    record['installedCandidate'] = 'sha'
    summary['message']['metadata']['context-managed:portable-summary'] = True
    assert ContextContinuity.native_history_input(c, 'work', 'sol') is None


def test_context_summary_matches_measured_model_and_omits_private_fields():
    usage = observation({'model':'small','provider':'test','usage':{'inputTokens':75},
                         'promptCostBasis':{'modelWindow':100,'instance':'one','private':'hidden'}})
    assert context_summary(usage) == {'model':'small','instance':'one','inputTokens':75,'modelWindow':100}
    assert context_summary({}) is None
    assert context_limit_summary({
        'model': 'gemini-4-neon',
        'rejectedInputTokens': 1_051_102,
        'promptCostBasis': {'modelWindow': 1_048_576, 'instance': 'gemini'},
    }) == {'model': 'gemini-4-neon', 'instance': 'gemini', 'inputTokens': 1_051_102, 'modelWindow': 1_048_576}
    assert context_limit_summary({'model': 'gemini-4-neon'}) is None


def test_context_limit_error_replaces_stale_low_percentage_badge():
    svc = object.__new__(AppService)
    svc.status_emitter = None
    svc.state = {'configurationRevision': 0}
    svc.performance_diagnostics = SimpleNamespace(measure=lambda *a, **kw: nullcontext())
    session = {
        'id': 's1',
        '_lastPromptUsage': {'model': 'gemini-4-neon', 'provider': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576, 'startedAt': 100.0},
        'lastRequestContext': {'model': 'gemini-4-neon', 'instance': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576},
        'nextMessageImpact': {'source': {'instance': 'gemini', 'model': 'gemini-4-neon'}, 'inputTokens': 93_015},
    }
    # Rejected request with known count replaces stale 9% badge with 100% rejected count.
    svc._ingest_runtime_execution(session, {
        'id': 'llm:2', 'kind': 'llm', 'phase': 'error', 'model': 'gemini-4-neon',
        'provider': 'gemini', 'sessionId': 's1', 'rootSessionId': 's1',
        'startedAt': 120.0, 'errorCode': 'context_limit', 'errorType': 'ContextLengthError',
        'rejectedInputTokens': 1_051_102,
        'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576},
    })
    assert session['lastRequestContext'] == {
        'model': 'gemini-4-neon', 'instance': 'gemini',
        'inputTokens': 1_051_102, 'modelWindow': 1_048_576,
    }
    assert 'nextMessageImpact' not in session

    # Rejected request without a token count clears stale badge instead of showing 9%.
    svc._ingest_runtime_execution(session, {
        'id': 'llm:3', 'kind': 'llm', 'phase': 'error', 'model': 'gemini-4-neon',
        'provider': 'gemini', 'sessionId': 's1', 'rootSessionId': 's1',
        'startedAt': 130.0, 'errorCode': 'context_limit', 'errorType': 'ContextLengthError',
        'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576},
    })
    assert session['lastRequestContext'] is None

    # Older/out-of-order or background/purpose context_limit errors must not overwrite newer state.
    session['_lastPromptUsage'] = {'model': 'gemini-4-neon', 'provider': 'gemini', 'inputTokens': 200_000, 'modelWindow': 1_048_576, 'startedAt': 150.0}
    session['lastRequestContext'] = {'model': 'gemini-4-neon', 'instance': 'gemini', 'inputTokens': 200_000, 'modelWindow': 1_048_576}
    svc._ingest_runtime_execution(session, {
        'id': 'llm:old', 'kind': 'llm', 'phase': 'error', 'model': 'gemini-4-neon',
        'provider': 'gemini', 'sessionId': 's1', 'rootSessionId': 's1',
        'startedAt': 140.0, 'errorCode': 'context_limit', 'rejectedInputTokens': 1_051_102,
        'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576},
    })
    svc._ingest_runtime_execution(session, {
        'id': 'llm:bg', 'kind': 'llm', 'phase': 'error', 'purpose': 'context_compaction',
        'model': 'gemini-4-neon', 'provider': 'gemini', 'sessionId': 's1', 'rootSessionId': 's1',
        'startedAt': 160.0, 'errorCode': 'context_limit', 'rejectedInputTokens': 1_051_102,
        'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576},
    })
    assert session['lastRequestContext']['inputTokens'] == 200_000


@pytest.mark.parametrize(
    'classification',
    [
        {'failure': {'category': 'context_limit'}},
        {'errorCode': 'context_limit'},
        {'errorType': 'ContextLengthError'},
    ],
)
def test_normalize_event_preserves_context_limit_classification_end_to_end(classification):
    """All recognized context_limit representations survive normalize_event -> _ingest_runtime_execution."""
    raw = {
        'type': 'execution.event',
        'event': {
            'id': 'llm:norm', 'kind': 'llm', 'phase': 'error',
            'model': 'gemini-4-neon', 'provider': 'gemini',
            'sessionId': 's1', 'rootSessionId': 's1', 'startedAt': 200.0,
            'rejectedInputTokens': 1_051_102,
            'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576, 'private': 'drop'},
            **classification,
        },
    }
    kind, public_event = normalize_event(raw, 's1')
    assert kind == 'execution.event'
    assert public_event['failure']['category'] == 'context_limit'
    assert public_event['rejectedInputTokens'] == 1_051_102
    assert public_event['promptCostBasis'] == {'instance': 'gemini', 'modelWindow': 1_048_576}

    svc = object.__new__(AppService)
    svc.status_emitter = None
    svc.state = {'configurationRevision': 0}
    svc.performance_diagnostics = SimpleNamespace(measure=lambda *a, **kw: nullcontext())
    session = {
        'id': 's1',
        '_lastPromptUsage': {'model': 'gemini-4-neon', 'provider': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576, 'startedAt': 100.0},
        'lastRequestContext': {'model': 'gemini-4-neon', 'instance': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576},
        'nextMessageImpact': {'source': {'instance': 'gemini', 'model': 'gemini-4-neon'}, 'inputTokens': 93_015},
    }
    svc._ingest_runtime_execution(session, public_event)
    assert session['lastRequestContext'] == {
        'model': 'gemini-4-neon', 'instance': 'gemini',
        'inputTokens': 1_051_102, 'modelWindow': 1_048_576,
    }
    assert 'nextMessageImpact' not in session


async def test_context_limit_rejected_tokens_survive_runtime_normalization_to_service():
    """End-to-end: ExecutionEvents -> normalize_event -> AppService._ingest_runtime_execution."""
    published = []
    ev = ExecutionEvents('s1', published.append)
    provider = SimpleNamespace(
        name='gemini',
        default_model='gemini-4-neon',
        get_info=lambda: {'id': 'gemini', 'defaults': {'model': 'gemini-4-neon', 'context_window': 1_048_576}},
    )
    request = SimpleNamespace(model='gemini-4-neon', metadata={})
    err = ContextLengthError('too big', provider='gemini', status_code=400)
    err.context_input_tokens = 1_051_102

    async def fail():
        raise err

    with pytest.raises(ContextLengthError):
        await ev._observed_provider_call('s1', provider, request, fail, foreground=True)

    assert len(published) == 2
    assert published[1]['event']['rejectedInputTokens'] == 1_051_102
    assert '_preflightInputTokens' not in published[0]['event']
    assert '_preflightInputTokens' not in published[1]['event']

    # Pass raw emitted event through the real transport allow-list (normalize_event).
    raw = {
        'type': 'execution.event',
        'event': {
            **published[1]['event'],
            'promptCostBasis': {'instance': 'gemini', 'modelWindow': 1_048_576, 'private': 'drop-me'},
        },
    }
    kind, public_event = normalize_event(raw, 's1')
    assert kind == 'execution.event'
    assert public_event['rejectedInputTokens'] == 1_051_102
    assert public_event['promptCostBasis'] == {'instance': 'gemini', 'modelWindow': 1_048_576}

    svc = object.__new__(AppService)
    svc.status_emitter = None
    svc.state = {'configurationRevision': 0}
    svc.performance_diagnostics = SimpleNamespace(measure=lambda *a, **kw: nullcontext())
    session = {
        'id': 's1',
        '_lastPromptUsage': {'model': 'gemini-4-neon', 'provider': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576, 'startedAt': 1.0},
        'lastRequestContext': {'model': 'gemini-4-neon', 'instance': 'gemini', 'inputTokens': 93_015, 'modelWindow': 1_048_576},
        'nextMessageImpact': {'source': {'instance': 'gemini', 'model': 'gemini-4-neon'}, 'inputTokens': 93_015},
    }
    svc._ingest_runtime_execution(session, public_event)
    assert session['lastRequestContext'] == {
        'model': 'gemini-4-neon',
        'instance': 'gemini',
        'inputTokens': 1_051_102,
        'modelWindow': 1_048_576,
    }
    assert 'nextMessageImpact' not in session


async def test_stream_context_limit_error_records_rejected_tokens_without_preflight_fallback():
    published = []
    ev = ExecutionEvents('s1', published.append)

    class StreamProvider:
        name = 'gemini'
        default_model = 'gemini-4-neon'

        def get_info(self):
            return {'id': 'gemini', 'defaults': {'model': 'gemini-4-neon', 'context_window': 1_048_576}}

        async def complete(self, request, **kwargs):
            return None

        async def stream(self, request, **kwargs):
            if False:
                yield {}
            err = ContextLengthError('too big', provider='gemini', status_code=400)
            err.context_input_tokens = 1_051_102
            raise err

    wrapped = ev.instrument_provider('s1', StreamProvider())
    request = SimpleNamespace(model='gemini-4-neon', metadata={})
    with pytest.raises(ContextLengthError):
        async for _ in wrapped.stream(request):
            pass

    assert published[-1]['event']['phase'] == 'error'
    assert published[-1]['event']['rejectedInputTokens'] == 1_051_102
    assert published[-1]['event']['failure']['category'] == 'context_limit'


async def test_predispatch_context_preparation_generation_failure_clears_stale_badge(tmp_path):
    """A pre-dispatch context_preparation ContextLengthError clears stale lastRequestContext."""
    svc = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await svc.dispatch('session.create', {'title': 'Fixture'})
        sid = svc.state['sessions'][0]['id']
        session = svc._session(sid, hydrate=False)
        session['collaborationGeneration'] = {'id': 'gen-1', 'terminal': False}
        session['_lastPromptUsage'] = {
            'model': 'gemini-4-neon', 'provider': 'gemini',
            'inputTokens': 93_015, 'modelWindow': 1_048_576, 'startedAt': 100.0,
        }
        session['lastRequestContext'] = {
            'model': 'gemini-4-neon', 'instance': 'gemini',
            'inputTokens': 93_015, 'modelWindow': 1_048_576,
        }
        session['nextMessageImpact'] = {
            'source': {'instance': 'gemini', 'model': 'gemini-4-neon'}, 'inputTokens': 93_015,
        }

        await svc.on_runtime_event('runtime.generation', {
            'event': 'generation.failed',
            'generation_id': 'gen-1',
            'input_ids': ['in-1'],
            'error_type': 'ContextLengthError',
            'error_category': 'context_limit',
            'error_stage': 'context_preparation',
            'sessionId': sid,
            'rootSessionId': sid,
        })

        assert session['lastRequestContext'] is None
        assert 'nextMessageImpact' not in session
    finally:
        await svc.close()
