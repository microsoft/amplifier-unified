"""Apply an operator-supplied provider scope before native inference."""

import json
import os


def check(provider_id, provider, defaults, request, options):
    raw = os.environ.get("AMPLIFIER_WEB_PROVIDER_SCOPE")
    if raw is None:
        return

    try:
        scope = json.loads(raw)
        allowed_provider = scope["provider"]
        allowed_models = scope["models"]
        destination = scope["destination"]
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid host provider scope") from None

    config = getattr(provider, "config", {})
    if provider_id != allowed_provider or config.get("base_url") != destination:
        raise ValueError("Provider connection is outside the host scope")
    if any(
        config.get(key) is not False
        for key in ("refusal_fallback_enabled", "fallback_on_overload")
    ):
        raise ValueError("Provider fallback is outside the host scope")

    requested = getattr(request, "model", None)
    model = options.get("model") or getattr(provider, "default_model", None)
    model = model or defaults.get("default_model") or defaults.get("model")
    for candidate in (model, requested) if requested is not None else (model,):
        if not isinstance(candidate, str) or not candidate or (allowed_models and candidate not in allowed_models):
            raise ValueError("Model is outside the host scope")
    return model
