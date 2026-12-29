"""Closed-vocabulary diagnostics for provider invalid-request rejections.

Extracts only bounded, content-free API metadata (HTTP status, allowlisted API
error code/type, sanitized structural field path, and closed rejection reason)
so users and support diagnostics can identify why a request was rejected and
recover safely without exposing prompts, tool arguments, custom names, or keys.
"""
from __future__ import annotations

import re
import sys

INVALID_REQUEST_CODES = frozenset({
    'computer_result_not_image',
    'invalid_image',
    'tool_configuration',
    'tool_history_mismatch',
    'history_payload_rejected',
    'unsupported_parameter',
    'provider_invalid_request',
})

API_ERROR_TYPES = frozenset({
    'invalid_request_error',
    'invalid_argument',
    'bad_request_error',
    'validation_error',
    'unprocessable_entity',
})

API_ERROR_CODES = frozenset({
    'invalid_value',
    'invalid_type',
    'missing_required_parameter',
    'unknown_parameter',
    'unsupported_parameter',
    'unsupported_value',
    'invalid_request',
    'invalid_request_error',
    'invalid_image',
    'invalid_image_format',
    'invalid_image_url',
    'invalid_base64',
    'image_parse_error',
    'unsupported_image_format',
    'image_too_large',
    'invalid_function_parameters',
    'string_above_max_length',
    'string_below_min_length',
    'array_above_max_length',
    'array_below_min_length',
    'integer_above_max_value',
    'integer_below_min_value',
    'decimal_above_max_value',
    'decimal_below_min_value',
    'empty_array',
    'duplicate_item',
    'invalid_encrypted_content',
    'previous_response_not_found',
    'item_not_found',
    'model_not_found',
})

_PARAM_ROOTS = frozenset({
    'input', 'messages', 'tools', 'tool_choice', 'reasoning', 'model',
    'instructions', 'system', 'max_output_tokens', 'max_tokens',
    'temperature', 'top_p', 'text', 'metadata', 'include',
    'previous_response_id', 'conversation', 'truncation', 'service_tier',
    'prompt_cache_key', 'prompt_cache_retention', 'thinking',
    'output_config', 'betas', 'container', 'parallel_tool_calls',
    'store', 'stream', 'response_format', 'context_management',
})

_PARAM_SEGMENTS = _PARAM_ROOTS | frozenset({
    'role', 'type', 'content', 'output', 'image', 'image_url', 'source',
    'data', 'media_type', 'url', 'detail', 'call_id', 'id', 'name',
    'arguments', 'parameters', 'input_schema', 'function', 'actions',
    'effort', 'summary', 'mode', 'context', 'encrypted_content', 'status',
    'namespace', 'format', 'schema', 'verbosity', 'budget_tokens',
    'tool_use_id', 'tool_call_id', 'tool_calls', 'file_id', 'file_data',
    'filename', 'items', 'pending_safety_checks',
    'acknowledged_safety_checks', 'properties', 'required',
})

_COMPUTER_RESULT_KINDS = frozenset({
    'unvalidated_image', 'text_or_invalid_image', 'error',
    'structured_result', 'content_blocks', 'unsupported_result',
})

_IMAGE_API_CODES = frozenset({
    'invalid_image', 'invalid_image_format', 'invalid_image_url',
    'invalid_base64', 'image_parse_error', 'unsupported_image_format',
    'image_too_large',
})

_PARAMETER_ROOTS = frozenset({
    'reasoning', 'thinking', 'temperature', 'top_p', 'max_output_tokens',
    'max_tokens', 'text', 'service_tier', 'truncation',
    'prompt_cache_key', 'prompt_cache_retention', 'output_config',
    'betas', 'response_format', 'parallel_tool_calls', 'store',
})

INVALID_REQUEST_ERROR_TYPES = frozenset({
    'InvalidRequestError',
    'BadRequestError',
})

_GENERIC_PROVIDER_ERROR_TYPES = frozenset({
    '',
    'Error',
    'ProviderError',
    'APIStatusError',
    'APIError',
})

_NON_INVALID_REQUEST_ERROR_TYPES = frozenset({
    'ContentFilterError',
    'AuthenticationError',
    'AccessDeniedError',
    'PermissionDeniedError',
    'RateLimitError',
    'QuotaExceededError',
    'NotFoundError',
    'ProviderUnavailableError',
    'ServiceUnavailableError',
    'NetworkError',
    'APIConnectionError',
    'LLMTimeoutError',
    'APITimeoutError',
    'TimeoutError',
    'AbortError',
    'StreamError',
    'ConfigurationError',
    'RuntimeError',
    'ValueError',
    'TypeError',
    'KeyError',
    'AttributeError',
    'OSError',
    'ConnectionError',
    'PermissionError',
    'FileNotFoundError',
    'ImportError',
    'ModuleNotFoundError',
})

_PARAM_SEGMENT_RE = re.compile(r'^([a-z][a-z0-9_]{0,40})(?:\[([0-9]{1,6})\])?$')
_PARAM_CANDIDATE_RE = re.compile(
    r"(?:['\"]([a-z][a-z0-9_.\[\]]{2,119})['\"]"
    r"|(?:^|[\s(])([a-z][a-z0-9_]*[\[.][a-z0-9_.\[\]]{1,110})(?=[\s:.,;)'\"]|$))"
)
_REQUEST_ID_RE = re.compile(
    r'(?:'
    r'(?:req|msg|resp|chatcmpl|cmpl|batch|gen)_[A-Za-z0-9]{8,64}'
    r'|chatcmpl-[A-Za-z0-9]{8,64}'
    r'|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
    r'|[0-9a-f]{16,64}'
    r')'
)


def sanitize_request_id(raw):
    """Accept only recognized opaque provider request-ID formats."""
    if not isinstance(raw, str):
        return None
    return raw if _REQUEST_ID_RE.fullmatch(raw) else None


def has_invalid_request_evidence(*, error_type=None, status=None, api_code=None, api_type=None):
    """Require explicit invalid-request evidence before falling back to invalid_request."""
    short_kind = error_type.rsplit('.', 1)[-1] if isinstance(error_type, str) else ''
    if short_kind in _NON_INVALID_REQUEST_ERROR_TYPES:
        return False
    if short_kind in INVALID_REQUEST_ERROR_TYPES:
        return True
    valid_status = type(status) is int and status in (400, 422)
    if type(status) is int and not valid_status:
        return False
    has_api_signal = (
        (isinstance(api_type, str) and api_type in API_ERROR_TYPES)
        or (isinstance(api_code, str) and api_code in API_ERROR_CODES)
    )
    if has_api_signal:
        return True
    return valid_status and short_kind in _GENERIC_PROVIDER_ERROR_TYPES


def sanitize_request_param(raw, *, require_structured=False):
    """Accept only closed-vocabulary provider request field paths and numeric indices."""
    if not isinstance(raw, str) or not 1 <= len(raw) <= 120:
        return None
    if require_structured and '[' not in raw and '.' not in raw:
        return None
    parts = raw.split('.')
    if not 1 <= len(parts) <= 8:
        return None
    root_match = _PARAM_SEGMENT_RE.fullmatch(parts[0])
    if not root_match or root_match.group(1) not in _PARAM_ROOTS:
        return None
    for part in parts[1:]:
        if re.fullmatch(r'[0-9]{1,6}', part):
            continue
        match = _PARAM_SEGMENT_RE.fullmatch(part)
        if not match or match.group(1) not in _PARAM_SEGMENTS:
            return None
    return raw


def _extract_param_from_text(text):
    if not isinstance(text, str):
        return None
    for match in _PARAM_CANDIDATE_RE.finditer(text[:2000]):
        candidate = match.group(1) or match.group(2)
        sanitized = sanitize_request_param(candidate, require_structured=True)
        if sanitized:
            return sanitized
    return None


def is_certified_invalid_request(error):
    """Certify amplifier_core.llm_errors.InvalidRequestError without importing SDKs."""
    module = sys.modules.get('amplifier_core.llm_errors')
    certified = getattr(module, 'InvalidRequestError', None) if module is not None else None
    return isinstance(certified, type) and isinstance(error, certified)


def _error_body_dict(error):
    body = getattr(error, 'body', None)
    if not isinstance(body, dict):
        return None
    nested = body.get('error')
    return nested if isinstance(nested, dict) else body


def _error_request_id(error):
    raw = getattr(error, 'request_id', None)
    if not isinstance(raw, str):
        headers = getattr(getattr(error, 'response', None), 'headers', None)
        if headers is not None and hasattr(headers, 'get'):
            raw = headers.get('x-request-id') or headers.get('request-id')
    return sanitize_request_id(raw)


def _sdk_error_fields(error):
    """Extract only bounded, non-content API metadata from an error or its cause."""
    status = api_code = api_type = param = request_id = None
    seen = set()
    current = error
    for _ in range(3):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        observed = getattr(current, 'status_code', None)
        if status is None and type(observed) is int and 400 <= observed <= 599:
            status = observed
        err_obj = _error_body_dict(current)
        raw_code = (err_obj.get('code') if err_obj else None) or getattr(current, 'code', None)
        if api_code is None and isinstance(raw_code, str) and raw_code in API_ERROR_CODES:
            api_code = raw_code
        raw_type = (err_obj.get('type') if err_obj else None) or getattr(current, 'type', None)
        if api_type is None and isinstance(raw_type, str) and raw_type in API_ERROR_TYPES:
            api_type = raw_type
        if param is None:
            raw_param = (err_obj.get('param') if err_obj else None) or getattr(current, 'param', None)
            param = sanitize_request_param(raw_param)
        if request_id is None:
            request_id = _error_request_id(current)
        current = getattr(current, '__cause__', None) or getattr(current, '__context__', None)
    return status, api_code, api_type, param, request_id


def _classify_reason(lowered, api_code, param):
    param_root = param.split('.', 1)[0].split('[', 1)[0] if param else None
    param_segments = {part.split('[', 1)[0] for part in param.split('.')} if param else set()
    if (api_code in _IMAGE_API_CODES
            or bool(param_segments & {'image', 'image_url'})
            or ('source' in param_segments and bool(param_segments & {'data', 'media_type'}))
            or 'invalidimageerror:' in lowered
            or (('base64' in lowered or 'image_url' in lowered or 'screenshot' in lowered
                 or ('image' in lowered and any(w in lowered for w in ('format', 'media_type', 'data url', 'parse', 'decode'))))
                and any(w in lowered for w in ('invalid', 'expected', 'malformed', 'missing', 'unsupported', 'could not', 'too large')))):
        return 'invalid_image'
    if (api_code == 'invalid_function_parameters'
            or param_root in {'tools', 'tool_choice'}
            or 'toolconfigurationerror:' in lowered
            or 'invalid schema for function' in lowered
            or (re.search(r'tools(?:\.[0-9]+|\[[0-9]+\])', lowered)
                and any(w in lowered for w in ('input tag', 'extra inputs are not permitted', 'input_schema', 'invalid', 'schema', 'parameters')))):
        return 'tool_configuration'
    if (any(marker in lowered for marker in (
            'no tool output found for',
            'no tool call found for',
            'canonical response call is missing its real result',
            'canonical response call has no unique following real result',
            'canonical neutral computer item disagrees',
            'missing namespace for function_call',
            'duplicate call_id',
            'unexpected tool_use_id',
            'tool_use ids were found without',
        ))
            or ('tool_use' in lowered and 'tool_result' in lowered)
            or ('tool_call_id' in lowered and any(w in lowered for w in ('missing', 'orphan', 'unexpected', 'did not have', 'without', 'duplicate', 'mismatch')))
            or ('function_call' in lowered and any(w in lowered for w in ('no tool output', 'missing output', 'missing namespace', 'without matching', 'unpaired')))):
        return 'tool_history_mismatch'
    if (api_code in {'invalid_encrypted_content', 'previous_response_not_found', 'item_not_found'}
            or (param is not None and param.startswith(('input[', 'input.', 'messages[', 'messages.')))
            or (('encrypted_content' in lowered or 'encrypted content' in lowered)
                and any(w in lowered for w in ('invalid', 'decrypt', 'corrupt', 'could not')))
            or re.search(r'(?:^|[\s\'"])(?:input|messages)(?:\[[0-9]+\]|\.[0-9]+)', lowered)):
        return 'history_payload_rejected'
    if (api_code in {'unsupported_parameter', 'unknown_parameter', 'unsupported_value'}
            or param_root in _PARAMETER_ROOTS
            or ('does not support' in lowered
                and any(w in lowered for w in ('reasoning.effort', 'reasoning.mode', 'reasoning.context',
                                               'text_verbosity', 'temperature', 'top_p', 'reasoning_effort')))):
        return 'unsupported_parameter'
    return None


def classify_invalid_request(text, *, status=None, api_code=None, api_type=None,
                             param=None, request_id=None, error_code=None,
                             tool_call_id=None, result_kind=None):
    """Map observed invalid-request signals to a closed, content-free vocabulary."""
    if error_code == 'computer_result_not_image':
        detail = {'code': 'computer_result_not_image'}
        if isinstance(tool_call_id, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', tool_call_id):
            detail['toolCallId'] = tool_call_id
        if isinstance(result_kind, str) and result_kind in _COMPUTER_RESULT_KINDS:
            detail['resultKind'] = result_kind
        return detail

    lowered = text.lower() if isinstance(text, str) else ''
    sanitized_param = sanitize_request_param(param) or (_extract_param_from_text(lowered) if lowered else None)
    metadata = public_provider_metadata({
        'httpStatus': status,
        'apiCode': api_code,
        'apiType': api_type,
        'param': sanitized_param,
        'requestId': request_id,
    })
    code = _classify_reason(lowered, (metadata or {}).get('apiCode'), (metadata or {}).get('param'))
    if code is None and metadata and metadata.get('httpStatus') in (None, 400, 422):
        code = 'provider_invalid_request'
    if code is None:
        return None
    return {'code': code, **(metadata or {})}


def extract_invalid_request_failure(error):
    """Build bounded providerFailure facts for a certified InvalidRequestError."""
    if not is_certified_invalid_request(error):
        return None
    status, api_code, api_type, param, request_id = _sdk_error_fields(error)
    text_parts = [str(error)]
    cause = error.__cause__ or error.__context__
    if cause is not None:
        text_parts.append(str(cause))
    return classify_invalid_request(
        ' '.join(text_parts),
        status=status,
        api_code=api_code,
        api_type=api_type,
        param=param,
        request_id=request_id,
        error_code=getattr(error, 'code', None),
        tool_call_id=getattr(error, 'tool_call_id', None),
        result_kind=getattr(error, 'result_kind', None),
    )


def public_provider_failure(value, *, include_local_ids=True):
    """Revalidate bounded providerFailure metadata; never accept arbitrary text."""
    if not isinstance(value, dict):
        return None
    code = value.get('code')
    if not isinstance(code, str):
        return None
    if code in {'function_call_truncated', 'media_binding_changed'}:
        return {'code': code} if set(value) == {'code'} else None
    if code not in INVALID_REQUEST_CODES:
        return None
    result = {'code': code, **(public_provider_metadata(value, include_local_ids=include_local_ids) or {})}
    if code == 'computer_result_not_image':
        if include_local_ids:
            call_id = value.get('toolCallId')
            if isinstance(call_id, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', call_id):
                result['toolCallId'] = call_id
        kind = value.get('resultKind')
        if isinstance(kind, str) and kind in _COMPUTER_RESULT_KINDS:
            result['resultKind'] = kind
    return result


def public_provider_metadata(value, *, include_local_ids=True):
    """Revalidate top-level failure.providerFailure metadata fields."""
    if not isinstance(value, dict):
        return None
    result = {}
    status = value.get('httpStatus')
    if type(status) is int and 400 <= status <= 599:
        result['httpStatus'] = status
    api_code = value.get('apiCode')
    if isinstance(api_code, str) and api_code in API_ERROR_CODES:
        result['apiCode'] = api_code
    api_type = value.get('apiType')
    if isinstance(api_type, str) and api_type in API_ERROR_TYPES:
        result['apiType'] = api_type
    param = sanitize_request_param(value.get('param'))
    if param is not None:
        result['param'] = param
    if include_local_ids:
        request_id = sanitize_request_id(value.get('requestId'))
        if request_id is not None:
            result['requestId'] = request_id
    return result or None
