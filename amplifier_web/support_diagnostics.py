"""Small allowlisted support facts; never export arbitrary exception payloads."""
import platform
from pathlib import Path
import re


def _context_recovery_fields(code, reason):
    from .context_continuity import TRANSITION_HOLD_REASONS
    from .context_failures import context_code
    if not context_code(code):
        return {}
    fields = {'contextRecoveryCode': code}
    if code == 'recovery_unreconciled' and type(reason) is str and reason in TRANSITION_HOLD_REASONS:
        fields['contextRecoveryReason'] = reason
    return fields


def environment():
    from . import __version__
    return {'applicationVersion': __version__, 'pythonVersion': platform.python_version(),
            'system': platform.system(), 'machine': platform.machine(),
            'kernel': platform.release(), 'wsl': 'microsoft' in platform.release().lower()}


def runtime_versions():
    from importlib.metadata import PackageNotFoundError, version
    result = {}
    for name in ('amplifier-core', 'amplifier-foundation', 'amplifier-module-loop-live',
                 'amplifier-module-provider-openai', 'amplifier-module-provider-anthropic'):
        try:
            result[name] = version(name)
        except PackageNotFoundError:
            pass
    return {'environment': environment(), 'packages': result}


def _is_certified_function_call_truncation(error):
    """Certify exact provider classes, never exception names or messages.

    A live exception's class belongs to an already-loaded module; reading
    sys.modules avoids importing unrelated provider SDKs inside an error
    handler. Older providers without this type retain their unknown diagnosis.
    """
    import sys
    if type(error).__name__ != 'FunctionCallTruncationError':
        return False
    for module_name in (
        'amplifier_module_provider_openai._response_handling',
        'amplifier_module_provider_gemini',
    ):
        module = sys.modules.get(module_name)
        certified = getattr(module, 'FunctionCallTruncationError', None) if module is not None else None
        if isinstance(certified, type) and type(error) is certified:
            return True
    return False


def _is_certified_media_binding_error(error):
    """Certify host media binding errors and OpenAI private-media refusals."""
    import sys
    host_media = sys.modules.get('amplifier_web.host.media')
    certified_host = getattr(host_media, 'MediaBindingInvalidated', None) if host_media is not None else None
    if isinstance(certified_host, type) and type(error) is certified_host:
        return True
    llm_errors = sys.modules.get('amplifier_core.llm_errors')
    invalid_request = getattr(llm_errors, 'InvalidRequestError', None) if llm_errors is not None else None
    if not (isinstance(invalid_request, type) and type(error) is invalid_request):
        return False
    media_mod = sys.modules.get('amplifier_module_provider_openai._media_request')
    if media_mod is None:
        return False
    media_file = getattr(media_mod, '__file__', None)
    if not isinstance(media_file, str) or not media_file:
        return False
    tb = error.__traceback__
    depth = 0
    while tb is not None and depth < 64:
        frame = tb.tb_frame
        if (frame.f_globals.get('__name__') == 'amplifier_module_provider_openai._media_request'
                and frame.f_code.co_filename == media_file):
            return True
        tb = tb.tb_next
        depth += 1
    return False


def exception_chain(error):
    import traceback
    chain, seen = [], set()
    while error is not None and id(error) not in seen and len(chain) < 5:
        seen.add(id(error))
        # File basenames/functions/line numbers only: no source code or locals.
        frames = [{'file': Path(frame.filename).name[:160],
                   'line': frame.lineno, 'function': frame.name[:160]}
                  for frame in traceback.extract_tb(error.__traceback__)[-12:]]
        item = {'errorType': type(error).__name__, 'frames': frames}
        if isinstance(error, OSError):
            for key in ('errno', 'winerror'):
                value = getattr(error, key, None)
                if type(value) is int and 0 <= value <= 0xFFFFFFFF:
                    item[key] = value
        from .request_refit import RequestFitChanged
        if isinstance(error, RequestFitChanged) and error.local_refusal:
            item['requestFit'] = {'reason': error.reason, 'components': list(error.components),
                                  **({'cause': error.cause} if error.cause else {})}
        if _is_certified_function_call_truncation(error):
            item['providerFailure'] = {'code': 'function_call_truncated'}
        elif _is_certified_media_binding_error(error):
            item['providerFailure'] = {'code': 'media_binding_changed'}
        else:
            from .invalid_request_diagnostics import extract_invalid_request_failure
            provider_failure = extract_invalid_request_failure(error)
            if provider_failure:
                item['providerFailure'] = provider_failure
        if type(error).__name__ == 'ContextRecoveryError':
            from .context_continuity import ContextRecoveryError
            if type(error) is ContextRecoveryError:
                item.update(_context_recovery_fields(error.code, error.reason))
        if type(error).__name__ == 'CompactionError':
            # Do not trust a plugin's class name or parse its message.
            try:
                from amplifier_module_context_managed.errors import CompactionError
            except ImportError:
                pass
            else:
                from .context_failures import context_code
                if type(error) is CompactionError and context_code(error.code):
                    item['compactionCode'] = error.code
        chain.append(item)
        error = error.__cause__ or error.__context__
    return chain


def public_exception_chain(value):
    """Revalidate bounded frames/refusal enums; never accept text or locals."""
    if not isinstance(value, list):
        return []
    result = []
    for item in value[:5]:
        if not isinstance(item, dict):
            continue
        kind = item.get('errorType')
        if not isinstance(kind, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,99}', kind):
            continue
        frames = item.get('frames')
        safe = []
        for frame in (frames[-12:] if isinstance(frames, list) else []):
            if not isinstance(frame, dict):
                continue
            file, function, line = frame.get('file'), frame.get('function'), frame.get('line')
            if (isinstance(file, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,160}', file)
                    and isinstance(function, str) and re.fullmatch(r'[A-Za-z0-9_.<>]{1,160}', function)
                    and type(line) is int and 0 < line <= 10_000_000):
                safe.append({'file': file, 'function': function, 'line': line})
        row = {'errorType': kind, 'frames': safe}
        for key in ('errno', 'winerror'):
            value = item.get(key)
            if type(value) is int and 0 <= value <= 0xFFFFFFFF:
                row[key] = value
        if kind == 'RequestFitChanged':
            from .request_refit import public_refusal
            refusal = public_refusal(item.get('requestFit'))
            if refusal:
                row['requestFit'] = refusal
        if (kind == 'FunctionCallTruncationError'
                and item.get('providerFailure') == {'code': 'function_call_truncated'}):
            row['providerFailure'] = {'code': 'function_call_truncated'}
        elif (kind in {'InvalidRequestError', 'MediaBindingInvalidated'}
              and item.get('providerFailure') == {'code': 'media_binding_changed'}):
            row['providerFailure'] = {'code': 'media_binding_changed'}
        elif kind == 'InvalidRequestError':
            from .invalid_request_diagnostics import public_provider_failure
            provider_failure = public_provider_failure(item.get('providerFailure'))
            if provider_failure and provider_failure['code'] not in {'function_call_truncated', 'media_binding_changed'}:
                row['providerFailure'] = provider_failure
        if kind == 'ContextRecoveryError':
            row.update(_context_recovery_fields(item.get('contextRecoveryCode'), item.get('contextRecoveryReason')))
        if kind == 'CompactionError':
            from .context_failures import context_code
            code = context_code(item.get('compactionCode'))
            if code:
                row['compactionCode'] = code
        result.append(row)
    return result


def terminal_exception_capture(value):
    """Only correlated manager failures may carry supplemental original frames."""
    if not isinstance(value, dict):
        return None
    def identity(raw):
        return isinstance(raw, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', raw)
    inputs = value.get('inputIds')
    generation = value.get('generationId')
    kind = value.get('errorType')
    chain = public_exception_chain(value.get('exceptionChain'))
    # loop-live reports this known ValueError subclass as its base type. Keep
    # that original terminal type; only the adapter-certified local subtype
    # can explain it without parsing a flattened exception message.
    local_refit = kind == 'ValueError' and terminal_request_refusal(chain)
    # Provider-local subtypes are likewise reduced to the native LLMError base.
    # A type name alone cannot explain that terminal.
    provider_truncation = kind == 'LLMError' and terminal_function_call_truncation(chain)
    media_binding = kind in {'ValueError', 'InvalidRequestError'} and terminal_media_binding_failure(chain)
    context_recovery = kind == 'RuntimeError' and terminal_context_recovery(chain)
    if (not identity(generation) or not isinstance(inputs, list) or not 1 <= len(inputs) <= 128
            or not all(identity(item) for item in inputs)
            or not isinstance(kind, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,99}', kind)
            or not chain or not (local_refit or provider_truncation or media_binding or context_recovery
                                 or any(item['errorType'] == kind for item in chain))):
        return None
    result = {'generationId': generation, 'inputIds': list(inputs),
              'errorType': kind, 'exceptionChain': chain}
    secondary = value.get('secondaryFailure')
    if isinstance(secondary, dict) and secondary.get('stage') == 'loop_exit':
        secondary_chain = public_exception_chain(secondary.get('exceptionChain'))
        if secondary_chain:
            result['secondaryFailure'] = {'stage': 'loop_exit', 'exceptionChain': secondary_chain}
    return result


def public_execution_failure(value):
    """Original loop exception metadata; no messages, SDK bodies or locals."""
    if not isinstance(value, dict) or value.get('stage') != 'execution':
        return None
    def identity(raw):
        return isinstance(raw, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', raw)
    if not identity(value.get('runtimeSessionId')):
        return None
    chain = public_exception_chain(value.get('exceptionChain'))
    if not chain:
        return None
    result = {'runtimeSessionId': value['runtimeSessionId'], 'stage': 'execution', 'exceptionChain': chain}
    if identity(value.get('generationId')):
        result['generationId'] = value['generationId']
    inputs = value.get('inputIds')
    if isinstance(inputs, list) and len(inputs) <= 128 and all(identity(item) for item in inputs):
        result['inputIds'] = list(inputs)
    return result


def terminal_context_recovery(chain):
    """The native loop may wrap the actual refusal once in ManagerTurnError."""
    index = 1 if chain and chain[0]['errorType'] == 'ManagerTurnError' else 0
    if len(chain) > index and chain[index]['errorType'] == 'ContextRecoveryError':
        return chain[index].get('contextRecoveryCode')
    return None


def terminal_compaction_code(chain):
    """Only the certified immediate cause, not an earlier handled failure."""
    index = 1 if chain and chain[0]['errorType'] == 'ManagerTurnError' else 0
    if len(chain) > index and chain[index]['errorType'] == 'CompactionError':
        return chain[index].get('compactionCode')
    return None


def terminal_request_refusal(chain):
    """Do not promote an earlier handled refusal over the actual failure."""
    if not chain:
        return None
    index = 1 if chain[0]['errorType'] == 'ManagerTurnError' else 0
    if len(chain) > index and chain[index]['errorType'] == 'RequestFitChanged':
        return chain[index].get('requestFit')
    return None


def terminal_function_call_truncation(chain):
    """Only the certified immediate cause, never an earlier handled exception."""
    index = 1 if chain and chain[0]['errorType'] == 'ManagerTurnError' else 0
    return bool(len(chain) > index
        and chain[index]['errorType'] == 'FunctionCallTruncationError'
        and chain[index].get('providerFailure') == {'code': 'function_call_truncated'})


def terminal_media_binding_failure(chain):
    """Only the certified immediate cause, never an earlier handled exception."""
    index = 1 if chain and chain[0]['errorType'] == 'ManagerTurnError' else 0
    return bool(len(chain) > index
        and chain[index]['errorType'] in {'InvalidRequestError', 'MediaBindingInvalidated'}
        and chain[index].get('providerFailure') == {'code': 'media_binding_changed'})


def terminal_invalid_request(chain):
    """Only the certified immediate InvalidRequestError cause, never an earlier error."""
    index = 1 if chain and chain[0]['errorType'] == 'ManagerTurnError' else 0
    if len(chain) > index and chain[index]['errorType'] == 'InvalidRequestError':
        from .invalid_request_diagnostics import public_provider_failure
        provider_failure = public_provider_failure(chain[index].get('providerFailure'))
        if provider_failure and provider_failure['code'] not in {'function_call_truncated', 'media_binding_changed'}:
            return provider_failure
    return None


def callback_rejection_detail(row):
    """Closed callback facts, not proof that earlier work had no effects."""
    callback = row.get('callback_kind')
    if ((row.get('type') != 'command.rejected' and row.get('event') != 'command.rejected')
            or not isinstance(callback, str)
            or callback not in {'input', 'child_report', 'child_event', 'bundle_turn', 'bundle_job'}
            or row.get('reason') != 'invalid_activation'
            or row.get('delivery') != 'not_admitted' or row.get('outcome') != 'unknown'):
        return {}
    result = {'callback_kind': callback, 'reason': 'invalid_activation',
              'delivery': 'not_admitted', 'outcome': 'unknown'}
    keys = {'input': ('input_id',), 'bundle_job': ('job_id', 'call_id'),
            'child_report': ('child_session_id', 'call_id'),
            'child_event': ('child_session_id', 'call_id')}.get(callback, ())
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value):
            result[key] = value
    index = row.get('report_index')
    if callback in {'child_report', 'child_event'} and type(index) is int and 0 <= index <= 2**31 - 1:
        result['report_index'] = index
    return result


def event_detail(row):
    result = {}
    for key in ('event', 'timestamp', 'ts', 'at', 'generation_id', 'session_id', 'sessionId',
                'rootSessionId', 'runtimeSessionId', 'generationId', 'inputId', 'request_id', 'response_id', 'tool_call_id', 'provider', 'model',
                'error_type', 'error_stage', 'error_category', 'disposition', 'operation',
                'bridgeId', 'action', 'errorType', 'phase', 'type', 'id', 'turnId', 'parentId', 'kind', 'startedAt', 'endedAt', 'scope'):
        value = row.get(key)
        if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:/+ -]{1,200}', value):
            result[key] = value
        elif type(value) in (int, float):
            result[key] = value
    for key in ('duration_ms', 'timeoutSeconds', 'elapsedSeconds', 'attempts', 'retryable'):
        if type(row.get(key)) in (int, float, bool):
            result[key] = row[key]
    result.update(callback_rejection_detail(row))
    from .context_failures import context_code
    if code := context_code(row.get('error_code')):
        result['error_code'] = code
    error = row.get('error')
    if isinstance(error, dict):
        kind = error.get('type')
        if isinstance(kind, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,99}', kind):
            result['errorType'] = kind
        message = error.get('msg', error.get('message', ''))
    else:
        message = error
    # Preserve this known application-generated diagnostic verbatim, never an
    # arbitrary SDK message which could embed private prompts or credentials.
    if isinstance(message, str):
        match = re.fullmatch(r'App bridge response timed out after ([0-9.]{1,10}) seconds '
            r'\(transport timeout, not normal coordination.wait expiry\)\.', message)
        if match:
            result['message'] = message
            result['timeoutSeconds'] = float(match[1])
    return result


def execution_detail(row):
    result = event_detail(row)
    failure = row.get('failure')
    if isinstance(failure, dict):
        result['failure'] = {key: failure[key] for key in
            ('category', 'errorType', 'stage', 'code', 'retryable') if key in failure}
        from .invalid_request_diagnostics import public_provider_metadata
        metadata = public_provider_metadata(failure.get('providerFailure'))
        if metadata:
            result['failure']['providerFailure'] = metadata
        result['failure']['exceptionChain'] = public_exception_chain(failure.get('exceptionChain', []))
    return result
