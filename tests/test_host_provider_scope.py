import json
from types import SimpleNamespace

import pytest

from amplifier_web.host.provider_scope import check


def test_host_provider_scope_checks_native_model_override_and_destination(monkeypatch):
    endpoint = "https://api.anthropic.com"
    monkeypatch.setenv("AMPLIFIER_WEB_PROVIDER_SCOPE", json.dumps({
        "provider": "anthropic", "destination": endpoint, "models": ["allowed"],
    }))
    provider = SimpleNamespace(default_model="allowed", config={
        "base_url": endpoint, "refusal_fallback_enabled": False,
        "fallback_on_overload": False,
    })
    request = SimpleNamespace(model="allowed")
    assert check("anthropic", provider, {}, request, {}) == "allowed"
    with pytest.raises(ValueError, match="Model is outside"):
        check("anthropic", provider, {}, request, {"model": "denied"})
    provider.config["base_url"] = "https://other.example"
    with pytest.raises(ValueError, match="Provider connection is outside"):
        check("anthropic", provider, {}, request, {})


@pytest.mark.asyncio
async def test_scoped_provider_denial_precedes_inference(monkeypatch):
    from unittest.mock import AsyncMock

    from amplifier_web.execution_events import ExecutionEvents

    endpoint = "https://api.anthropic.com"
    monkeypatch.setenv("AMPLIFIER_WEB_PROVIDER_SCOPE", json.dumps({
        "provider": "anthropic", "destination": endpoint, "models": ["allowed"],
    }))
    complete = AsyncMock()
    provider = SimpleNamespace(
        complete=complete,
        default_model="allowed",
        config={
            "base_url": endpoint,
            "refusal_fallback_enabled": False,
            "fallback_on_overload": False,
        },
        get_info=lambda: {"id": "anthropic", "defaults": {"default_model": "allowed"}},
    )
    scoped = ExecutionEvents("root", AsyncMock()).instrument_provider("root", provider)

    with pytest.raises(ValueError, match="Model is outside"):
        await scoped.complete(SimpleNamespace(model="allowed"), model="denied")
    complete.assert_not_awaited()

    provider.config["base_url"] = "https://other.example"
    with pytest.raises(ValueError, match="Provider connection is outside"):
        await scoped.complete(SimpleNamespace(model="allowed"))
    complete.assert_not_awaited()
