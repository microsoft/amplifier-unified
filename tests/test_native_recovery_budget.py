"""Explicit recovery uses real Context fitting with durable host call admission."""
import asyncio
import copy
import json

import pytest

from amplifier_web.context_continuity import ContextRecoveryError
from amplifier_web.host.config import app_home
from test_context_continuity import (
    bind_continuity_recovery_guards,
    native_fixture,
    native_history,
)


async def recovery_case(path, source, maximum=1):
    # Use the per-test app home supplied by conftest. On Windows the real
    # private writer must create and validate its own directory/ACL boundary.
    # A sibling pytest temporary directory is deliberately outside that owner.
    directory = app_home() / 'sessions' / path.name
    values = await native_fixture(directory, source)
    coordinator, raw, _, adapter, _, _, prepare = values
    coordinator.context.config['summary_max_calls'] = maximum
    bind_continuity_recovery_guards(coordinator, adapter, {'selection': 'unchanged'})
    return coordinator, raw, adapter, prepare


async def test_old_context_cannot_start_unbounded_explicit_recovery(tmp_path):
    coordinator, raw, adapter, _ = await recovery_case(tmp_path, native_history())
    coordinator.register_capability('context.recovery.bounded_native', None)
    with pytest.raises(ContextRecoveryError, match='native_recovery_unsupported'):
        await adapter.request_recovery('bounded-only', 0)
    assert not adapter.recovery_path.exists()
    assert not raw.compactions and not raw.sent


async def test_native_recovery_reserves_before_call_and_commits_exact_result(tmp_path):
    source = native_history()
    coordinator, raw, adapter, prepare = await recovery_case(tmp_path, source)
    compact = raw.compact_context
    observed = []

    async def inspect_reservation(request):
        journal = json.loads(adapter.recovery_path.read_text())
        record = journal['attempts'][journal['current']]
        observed.append(copy.deepcopy(record['calls']))
        assert record['maxCalls'] == 1
        assert record['calls'][-1]['state'] == 'reserved'
        return await compact(request)

    raw.compact_context = inspect_reservation
    pending = await adapter.request_recovery('one-paid-call', 0)
    assert pending['logicalCalls'] == 0 and pending['maxCalls'] == 1
    result = await prepare()
    assert result['outcome'] == 'recovered'
    assert len(observed) == len(raw.compactions) == 1
    record = adapter._recovery_record()
    assert record['state'] == 'committed'
    assert record['calls'][0]['state'] == 'completed'
    assert record['completedParts'] == 1
    assert record['verification']['after'] < record['verification']['before']
    assert await coordinator.context.get_messages() == source
    assert not raw.sent
    # The same intent is read-only after success, including its used allowance.
    assert (await adapter.request_recovery('one-paid-call', 0))['logicalCalls'] == 1
    assert len(raw.compactions) == 1


async def test_native_recovery_budget_exhaustion_preserves_confirmed_prefix(tmp_path):
    source = native_history()
    source[2:2] = [row for index in range(8) for row in (
        {'role': 'user', 'content': f'Historical instruction {index}.'},
        {'role': 'assistant', 'content': 'FILLER:' + 'large evidence ' * 1800},
    )]
    coordinator, raw, adapter, prepare = await recovery_case(tmp_path, source)
    await adapter.request_recovery('bounded-campaign', 0, target_bytes=50000)
    with pytest.raises(Exception, match='summary_work_paused|recovery_budget_exhausted'):
        await prepare()
    record = adapter._recovery_record()
    assert record['state'] == 'refused'
    assert len(raw.compactions) == len(record['calls']) == 1
    assert record['calls'][0]['state'] == 'completed'
    assert record['completedParts'] == 1 and record['progress']
    assert not adapter.path.exists()  # A partial non-fitting prefix is not active.
    assert await coordinator.context.get_messages() == source
    retained = adapter.recovery_path.read_bytes()
    _, next_raw, restarted, _ = await recovery_case(tmp_path, source)
    status = await restarted.request_recovery('bounded-campaign', 0, target_bytes=50000)
    assert status['state'] == 'refused' and status['logicalCalls'] == status['maxCalls'] == 1
    assert restarted.recovery_path.read_bytes() == retained
    assert not next_raw.compactions and not next_raw.sent


async def test_stop_during_native_call_preserves_reservation_without_replay(tmp_path):
    source = native_history()
    _, raw, adapter, prepare = await recovery_case(tmp_path, source)

    async def interrupted(request):
        assert adapter._recovery_record()['calls'][-1]['state'] == 'reserved'
        raise asyncio.CancelledError()

    raw.compact_context = interrupted
    await adapter.request_recovery('interrupted-paid-call', 0)
    with pytest.raises(asyncio.CancelledError):
        await prepare()
    record = adapter._recovery_record()
    assert record['state'] == 'unknown'
    assert record['calls'][0]['state'] == 'reserved'
    retained = adapter.recovery_path.read_bytes()
    _, next_raw, restarted, _ = await recovery_case(tmp_path, source)
    status = await restarted.request_recovery('interrupted-paid-call', 0)
    assert status['state'] == 'unknown' and status['unconfirmedCalls'] == 1
    with pytest.raises(ContextRecoveryError, match='recovery_unreconciled'):
        await restarted.request_recovery('different-command-cannot-replay', 0)
    assert restarted.recovery_path.read_bytes() == retained
    assert not next_raw.compactions and not next_raw.sent
