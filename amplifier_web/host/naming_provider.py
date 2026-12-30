"""One bounded utility request routed through Chat helpers configuration."""
import inspect
import logging
from pathlib import Path

log = logging.getLogger('amplifier_module_hooks_session_naming')


def _provider_priority(provider):
    prio = getattr(provider, 'priority', None)
    if prio is None:
        config = getattr(provider, 'config', None) or {}
        if isinstance(config, dict):
            prio = config.get('priority', 100)
    return prio if isinstance(prio, (int, float)) and not isinstance(prio, bool) else 100


def role_provider(providers, name):
    """Match a role target against mounted provider instances, including custom instance names."""
    if name in providers:
        return name, providers[name]
    if not isinstance(name, str) or not name.strip():
        raise ValueError('Naming role must identify a mounted provider instance.')
    target = name.strip().lower()
    bare = target.removeprefix('provider-')
    matches = []
    for index, (key, value) in enumerate(providers.items()):
        key_lower = str(key).lower()
        prov_name = str(getattr(value, 'name', '') or '').lower()
        prov_module = str(getattr(value, 'module', '') or '').lower()
        if (target in key_lower or bare in key_lower
                or prov_name in {target, bare} or prov_module in {target, 'provider-' + bare}):
            matches.append((_provider_priority(value), index, key, value))
    if not matches:
        raise ValueError('Naming role must identify a mounted provider instance; choose an available naming connection.')
    _, _, key, value = min(matches)
    return key, value


async def _call_mounted(hook, provider, prompt, *, model=None, effort=None, effort_auto=False, binding_key=None, timeout=60.0):
    import asyncio
    from amplifier_core import ChatRequest, Message
    import time as _time
    from ..chat_helpers import record_rejected_auto_effort
    from ..provider_test import is_unsupported_effort_error

    stamped = hook._stamped_provider(provider)
    if stamped is None:
        raise ValueError('Naming cannot attribute the selected provider request; no call was sent.')
    info = provider.get_info() if hasattr(provider, 'get_info') else None
    if inspect.isawaitable(info):
        info = await info
    defaults = getattr(info, 'defaults', {}) or {}
    config = getattr(provider, 'config', {}) or {}
    auth_mode = defaults.get('auth_mode') or config.get('auth_mode')
    deadline = _time.monotonic() + float(timeout)

    async def invoke(selected_effort):
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Naming provider timed out.')
        extra = {'reasoning_effort': selected_effort} if selected_effort else {}
        request = ChatRequest(
            messages=[Message(role='user', content=prompt)],
            model=model,
            metadata={'stream': False},
            max_output_tokens=None if auth_mode == 'chatgpt_plan' else 1024,
            **extra,
        )
        return await asyncio.wait_for(stamped.complete(request, extended_thinking=False), remaining)

    # Deliberately do not copy the foreground output or reasoning selection.
    effort_fallback = False
    try:
        reply = await invoke(effort)
    except Exception as exc:
        if not (effort_auto and effort and is_unsupported_effort_error(exc)):
            raise
        if (deadline - _time.monotonic()) <= 0.25:
            raise
        reply = await invoke(None)
        effort_fallback = True
    blocks = getattr(reply, 'content', None) or []
    text = ''.join(
        getattr(block, 'text', '') for block in blocks
        if getattr(block, 'type', 'text') == 'text' and isinstance(getattr(block, 'text', None), str)
    )
    if not text.strip():
        log.warning('The naming provider returned no text; the current name was kept.')
    elif effort_fallback and binding_key and model and effort:
        record_rejected_auto_effort(binding_key, model, effort)
    return text or None


async def complete(hook, prompt):
    providers = hook.coordinator.get('providers') or {}
    home = getattr(hook, 'naming_home', None)
    workspace = getattr(hook, 'naming_workspace', None)

    # Prefer unified Chat helpers resolution when saved settings configure a provider.
    if home is not None:
        from ..chat_helpers import record_rejected_auto_effort, resolve_helper_model
        from ..provider_catalog import ProviderCatalog
        from ..setup import SetupManager
        try:
            catalog = ProviderCatalog(Path(home) / 'cache' / 'provider-catalogs.json')
            setup = SetupManager(home, global_only=True, allow_missing_workspace=True, catalog=catalog)
            resolved = resolve_helper_model(setup, workspace)
        except (OSError, ValueError):
            resolved = {'configured': False}
        if resolved.get('configured') and resolved.get('provider'):
            target_id = resolved['provider']
            if target_id in providers:
                return await _call_mounted(
                    hook, providers[target_id], prompt,
                    model=resolved.get('model'),
                    effort=resolved.get('effort'),
                    effort_auto=bool(resolved.get('effortAuto', False)),
                    binding_key=resolved.get('bindingKey'),
                )
            result = await setup.probe(
                'helper.complete',
                {
                    'id': target_id,
                    'model': resolved.get('model'),
                    'effort': resolved.get('effort'),
                    'effortAuto': bool(resolved.get('effortAuto', False)),
                    'prompt': prompt,
                    'maxOutputTokens': 1024,
                    'timeout': 60,
                },
                str(workspace or home),
            )
            if (result.get('effortFallback') and resolved.get('effortAuto')
                    and resolved.get('bindingKey') and resolved.get('model') and resolved.get('effort')):
                record_rejected_auto_effort(resolved['bindingKey'], resolved['model'], resolved['effort'])
            text = result.get('text') or ''
            if not text:
                log.warning('The naming helper returned no text; the current name was kept.')
            return text or None

    # Fallback when no saved global providers exist (e.g., isolated unit tests).
    name, provider = hook._select_session_provider(providers)
    if provider is None:
        raise ValueError('The selected naming provider is unavailable.')
    model = getattr(hook, 'selected_model', None)
    if hook.config.model_role:
        resolver = hook.coordinator.get_capability('model_role_resolver')
        if resolver is None and getattr(hook, 'explicit_role', False):
            raise ValueError('The explicit naming role needs a model-role resolver; no default connection was substituted.')
        if resolver is not None:
            resolved_roles = await resolver.resolve(hook.config.model_role)
            if not resolved_roles:
                raise ValueError('The configured naming role has no available candidate; no other connection was used.')
            name, provider = role_provider(providers, resolved_roles[0].provider)
            model = resolved_roles[0].model
            if not isinstance(model, str) or not model.strip():
                raise ValueError('The configured naming role did not select a model.')
    return await _call_mounted(hook, provider, prompt, model=model)
