"""Query a provider's public setup APIs without starting a conversation."""
from __future__ import annotations
import asyncio
from collections.abc import Mapping
import inspect
import json
import os
import sys

# This file is launched by path in the isolated runtime, where the host package
# is not installed. Expose only app code, never the host's site-packages.
if not __package__:
    from runtime_bootstrap import bootstrap_app_package
    bootstrap_app_package()

from amplifier_web.provider_environment import (
    close_provider,
    config_schema,
    construct_provider,
    construct_schema_provider,
    materialize_provider_config,
    provider_class,
)


def public(value):
    if hasattr(value, 'model_dump'): value=value.model_dump(mode='json')
    if isinstance(value, dict):
        if value.get('field_type')=='secret': return {key:public(item) for key,item in value.items() if key not in {'default','value'}}
        return {key:public(item) for key,item in value.items()
                if not any(word in key.lower() for word in ('api_key','password','access_token','refresh_token','github_token','secret'))}
    if isinstance(value,(tuple,list)): return [public(item) for item in value]
    return value


async def model_list_info(provider):
    """Read optional facts about the canonical list_models API, never list twice.

    Legacy list_models implementations may be static or fall back on errors.
    Neither their name nor selector support establishes strict API provenance.
    Unknown metadata versions remain unverified, without guessing new semantics.
    """
    method = getattr(provider, 'get_model_list_info', None)
    if not callable(method) or not callable(getattr(provider, 'list_models', None)):
        return None
    result = method()
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, Mapping):
        raise ValueError('Invalid provider model-list metadata')
    if type(result.get('version')) is not int or result['version'] != 1:
        return None
    if result.get('source') not in {'provider-api', 'configured', 'static', 'simulated', 'unsupported'}:
        return None
    return public(dict(result))


async def listed_models(provider, *, filters=None, require_api=False):
    """Consume canonical listing with provider-owned defaults or explicit scope.

    No-argument calls preserve provider configuration/defaults. Only advertised
    selectors receive a keyword; an explicit empty mapping is not replaced by
    defaults. Unified owns caching, not provider recommendation algorithms.
    """
    info = await model_list_info(provider)
    if require_api and (info is None or info['source'] != 'provider-api'):
        from amplifier_web.probe_diagnostics import HostProbeFailure
        raise HostProbeFailure('not-verifiable')
    if info is None or info['source'] == 'unsupported':
        return {'models': [], 'modelsSupported': False, 'modelsProvenance': 'unsupported'}
    kwargs = {}
    if filters is not None:
        if not isinstance(filters, Mapping) or info.get('filters_keyword') != 'filters':
            raise ValueError('Provider does not advertise the requested model filters')
        kwargs['filters'] = dict(filters)
    result = provider.list_models(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    if not isinstance(result, list):
        raise ValueError('Invalid provider model list')
    models = public(result)
    if any(not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'] for row in models):
        raise ValueError('Invalid provider model IDs')
    provenance = info['source']
    if provenance == 'provider-api':
        try:
            refreshed = await model_list_info(provider)
        except Exception:
            refreshed = None
        if isinstance(refreshed, dict) and refreshed.get('source') == provenance:
            info = refreshed
    return {'models': models, 'modelsSupported': True,
            'modelsProvenance': provenance, 'modelListInfo': info}


class ProbeFailure(ValueError):
    def __init__(self, module, stage, cause):
        self.diagnostic = {'module': module, 'stage': stage, 'category': type(cause).__name__[:80]}
        super().__init__(f'Connection discovery failed at {stage} ({type(cause).__name__[:80]}). Check this connection and refresh to retry.')


async def query(request):
    progress = {'stage': 'import'}
    from amplifier_web.probe_diagnostics import HostProbeFailure
    from amplifier_web.runtime_preparation import preparation_scope
    try:
        # Discovery runs in the selected runtime too. Keep its source and
        # dependency policy through provider construction, calls and cleanup.
        with preparation_scope() as preparation:
            return await _query(request, progress,
                install_deps=not preparation.get('runtimePreparation', {}).get('immutable', False))
    except HostProbeFailure:
        raise
    except Exception as exc:
        # Foundation strict activation wraps module preparation failures in
        # ModuleActivationError with the underlying cause (such as
        # SourceResolutionDenied) attached via __cause__. Preserve that cause.
        cause = (exc.__cause__ if type(exc).__name__ == 'ModuleActivationError'
                 and isinstance(exc.__cause__, Exception) else exc)
        raise ProbeFailure(request.get('module'), progress['stage'], cause) from None


async def _prepare_provider(request, progress, *, install_deps=True, strip_helper_config=False):
    """Prepare module source, inspect schema once, and construct one live provider.

    Captures provider state-file defaults BEFORE changing AMPLIFIER_HOME so
    shared-home paths remain accurate. Caller owns closing the returned provider.
    """
    from amplifier_web.provider_state_files import state_file_defaults
    state_files = state_file_defaults(request['module'])
    source = request.get('source')
    if not source:
        try:
            provider_class(request['module'])
        except ImportError:
            source = request.get('fallbackSource')
    if source:
        progress['stage'] = 'preparation'
        from amplifier_foundation import Bundle
        os.environ['AMPLIFIER_HOME'] = request['registryHome']
        from amplifier_web.source_imports import prepare
        bundle = Bundle.from_dict({'bundle': {'name': 'provider-setup'}, 'providers': [{'module': request['module'], 'source': source}]})
        await prepare(bundle, strict=True, install_deps=install_deps)
    progress['stage'] = 'import'
    cls = provider_class(request['module'])
    # Metadata gets no credentials/config, except the saved endpoint when the
    # public constructor requires it. No model-list or inference call is made.
    progress['stage'] = 'schema'
    schema_provider = construct_schema_provider(cls, request.get('config', {}))
    try:
        info = schema_provider.get_info()
        if inspect.isawaitable(info):
            info = await info
        schema = await config_schema(schema_provider, info=info)
        image_info = None
        if callable(getattr(schema_provider, 'get_image_generation_info', None)):
            image_info = schema_provider.get_image_generation_info()
            if inspect.isawaitable(image_info):
                image_info = await image_info
    finally:
        await close_provider(schema_provider)
    if request.get('action') == 'providers.schema':
        return None, None, public(info), public(schema), public(image_info)
    progress['stage'] = 'configuration'
    config = request.get('config', {})
    if strip_helper_config or request.get('action') in {'helper.complete', 'naming.complete'}:
        config = {key: value for key, value in config.items()
                  if key not in {'model', 'fallback_on_overload', 'refusal_fallback_enabled', 'fallback_retry_count'}}
    config = materialize_provider_config(config, schema)
    config = {**state_files, **config}
    if request['module'] == 'provider-github-copilot' and config.get('github_token'):
        os.environ['COPILOT_AGENT_TOKEN'] = config['github_token']
    progress['stage'] = 'construction'
    provider = construct_provider(cls, config)
    try:
        progress['stage'] = 'metadata'
        raw_info = provider.get_info()
        if inspect.isawaitable(raw_info):
            raw_info = await raw_info
        return provider, config, public(raw_info), public(schema), public(image_info)
    except BaseException:
        await close_provider(provider)
        raise


async def _query(request, progress, *, install_deps=True):
    provider, config, info, schema, image_info = await _prepare_provider(
        request, progress, install_deps=install_deps
    )
    if provider is None:
        return {'info': info, 'configSchema': schema, 'imageGeneration': image_info}

    async def invoke(name):
        value = getattr(provider, name)()
        return await value if inspect.isawaitable(value) else value

    try:
        result = {'info': info, 'configSchema': schema, 'imageGeneration': image_info}
        if request['action'] == 'providers.imageModels':
            supported = callable(getattr(provider, 'list_image_models', None)) and isinstance(image_info, dict)
            result['imageModelsSupported'] = supported
            result['imageModels'] = public(await invoke('list_image_models')) if supported else []
            return result
        if request['action'] in {'helper.complete', 'naming.complete'}:
            from amplifier_web.provider_test import helper_completion
            outcome = await helper_completion(
                provider,
                config,
                request.get('model'),
                request['prompt'],
                system_prompt=request.get('systemPrompt'),
                effort=request.get('effort'),
                effort_auto=bool(request.get('effortAuto', False)),
                max_output_tokens=request.get('maxOutputTokens', 1024 if request['action'] == 'naming.complete' else 2048),
                timeout=request.get('timeout', 60 if request['action'] == 'naming.complete' else 30),
                info=info,
            )
            result['helper'] = outcome
            if request['action'] == 'naming.complete':
                result['naming'] = {'error': outcome['error']} if 'error' in outcome else {'text': outcome['text']}
            return result
        if request['action'] == 'providers.testMessage':
            from amplifier_web.provider_test import test_message
            result['messageTest'] = await test_message(provider, config, request.get('model'), info)
            return result
        progress['stage'] = 'models'
        result.update(await listed_models(provider, require_api=request['action'] == 'providers.test'))
        result['supports'] = {'test': result.get('modelsProvenance') == 'provider-api'}
        if request['action'] == 'providers.test':
            result['test'] = {'reachable': True, 'modelCount': len(result['models']), 'method': 'provider.list_models'}
        return result
    finally:
        await close_provider(provider)


def _format_probe_exception(exc: Exception) -> dict:
    from amplifier_web.probe_diagnostics import HostProbeFailure
    if isinstance(exc, HostProbeFailure):
        return {
            'error': exc.public_message,
            'publicFailureCode': exc.code,
            'diagnostic': exc.diagnostic,
        }
    if isinstance(exc, ProbeFailure):
        return {
            'error': str(exc),
            'diagnostic': exc.diagnostic,
            'authenticationRequired': exc.diagnostic['category'] == 'AuthenticationError',
        }
    kind = type(exc).__name__
    hint = 'Check the saved credentials and endpoint, then retry.'
    if isinstance(exc, ImportError):
        hint = 'This provider module is not installed in the app runtime yet. Prepare a conversation with its bundle first.'
    return {
        'error': f'Provider setup failed ({kind}). {hint}',
        'authenticationRequired': kind == 'AuthenticationError',
    }


async def _serve_helper_worker(proto_out) -> None:
    """Serve bounded length-prefixed helper.complete requests on one warm provider."""
    from amplifier_web.helper_worker import read_frame_sync, write_frame_sync
    from amplifier_web.probe_diagnostics import HostProbeFailure
    from amplifier_web.provider_test import helper_completion
    from amplifier_web.runtime_preparation import preparation_scope

    progress = {'stage': 'import'}
    provider = None
    with preparation_scope() as preparation:
        install_deps = not preparation.get('runtimePreparation', {}).get('immutable', False)
        init_req = await asyncio.to_thread(read_frame_sync, sys.stdin.buffer)
        if init_req is None or init_req.get('action') == 'shutdown':
            return
        if init_req.get('action') != 'init':
            write_frame_sync(proto_out, {'error': 'Helper worker expected an init frame.'})
            return
        try:
            provider, config, info, _, _ = await _prepare_provider(
                init_req, progress, install_deps=install_deps, strip_helper_config=True
            )
        except HostProbeFailure as exc:
            write_frame_sync(proto_out, _format_probe_exception(exc))
            return
        except Exception as exc:
            cause = (exc.__cause__ if type(exc).__name__ == 'ModuleActivationError'
                     and isinstance(exc.__cause__, Exception) else exc)
            write_frame_sync(proto_out, _format_probe_exception(
                ProbeFailure(init_req.get('module'), progress['stage'], cause)
            ))
            return

        write_frame_sync(proto_out, {'ready': True})
        try:
            while True:
                req = await asyncio.to_thread(read_frame_sync, sys.stdin.buffer)
                if req is None or req.get('action') == 'shutdown':
                    break
                req_id = req.get('id')
                if req.get('action') != 'helper.complete':
                    write_frame_sync(proto_out, {'id': req_id, 'error': 'Unsupported helper worker action.'})
                    continue
                outcome = await helper_completion(
                    provider,
                    config,
                    req.get('model'),
                    req['prompt'],
                    system_prompt=req.get('systemPrompt'),
                    effort=req.get('effort'),
                    effort_auto=bool(req.get('effortAuto', False)),
                    max_output_tokens=req.get('maxOutputTokens', 2048),
                    timeout=req.get('timeout', 30),
                    info=info,
                )
                write_frame_sync(proto_out, {'id': req_id, 'helper': outcome})
        finally:
            if provider is not None:
                await close_provider(provider)


def main():
    if '--helper-worker' in sys.argv[1:]:
        # Protect binary protocol frames from provider prints, including native SDK stdout.
        proto_out = os.fdopen(os.dup(sys.stdout.fileno()), 'wb')
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        sys.stdout = sys.stderr
        try:
            from amplifier_web.probe_git import query as owned_query
            asyncio.run(owned_query(_serve_helper_worker(proto_out)))
        except Exception as exc:
            from amplifier_web.helper_worker import write_frame_sync
            try:
                write_frame_sync(proto_out, _format_probe_exception(exc))
            except Exception:
                pass
        finally:
            try:
                proto_out.close()
            except Exception:
                pass
        return

    # Protect the protocol from provider prints, including native SDK stdout.
    output = os.fdopen(os.dup(sys.stdout.fileno()), 'w')
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdout = sys.stderr
    try:
        request = json.loads(sys.stdin.readline())
        from amplifier_web.probe_git import query as owned_query
        result = asyncio.run(owned_query(query(request)))
    except Exception as exc:
        result = _format_probe_exception(exc)
    output.write(json.dumps(result) + '\n')
    output.flush()


if __name__ == '__main__':
    main()
