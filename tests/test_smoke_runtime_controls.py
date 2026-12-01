"""The opt-in provider smoke must isolate homes and never manufacture replies."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.smoke_runtime_controls import LiveProvider, isolated_homes


def test_smoke_rejects_an_outside_mutable_home_before_model_use(tmp_path, monkeypatch):
    for name in ('HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_WEB_HOME',
                 'AMPLIFIER_SESSION_STATE_HOME', 'AMPLIFIER_TERMINAL_HOME'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path.parent / 'outside'))
    with pytest.raises(ValueError, match='AMPLIFIER_HOME'):
        isolated_homes(tmp_path)


def test_smoke_rejects_real_account_home_even_with_isolated_environment(tmp_path, monkeypatch):
    import pwd
    for name in ('HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_WEB_HOME',
                 'AMPLIFIER_SESSION_STATE_HOME', 'AMPLIFIER_TERMINAL_HOME'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(tmp_path.parent)))
    with pytest.raises(ValueError, match='account home'):
        isolated_homes(tmp_path)


async def test_delivery_barrier_preserves_the_actual_provider_response_once():
    response = SimpleNamespace(tool_calls=[SimpleNamespace(id='actual-provider-call', name='effect')], usage=None)
    requests = []
    async def complete(request, **kwargs):
        requests.append(request)
        return response
    gate = object.__new__(LiveProvider)
    gate.provider = SimpleNamespace(complete=complete)
    gate.calls, gate.hold, gate.waiting, gate.gate = [], True, False, asyncio.Event()
    request = SimpleNamespace(messages=['PRESERVE_STEERING'])
    task = asyncio.create_task(gate.complete(request))
    await asyncio.sleep(0)
    assert requests == [request] and gate.waiting and not task.done()
    assert gate.calls == [{'index': 1, 'returned': True, 'steeringPresent': True,
                          'toolCalls': [{'id': 'actual-provider-call', 'name': 'effect'}], 'usage': None}]
    gate.gate.set()
    assert await task is response and requests == [request]
    assert gate.waiting is False


async def test_uncertain_provider_error_is_not_retried_or_replaced():
    requests = []
    async def complete(request, **kwargs):
        requests.append(request)
        raise RuntimeError('uncertain original request')
    gate = object.__new__(LiveProvider)
    gate.provider = SimpleNamespace(complete=complete)
    gate.calls, gate.hold, gate.waiting, gate.gate = [], True, False, asyncio.Event()
    request = SimpleNamespace(messages=[])
    with pytest.raises(RuntimeError, match='uncertain original'):
        await gate.complete(request)
    assert requests == [request] and gate.calls[0]['returned'] is False and not gate.waiting
