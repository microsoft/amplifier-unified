"""Passive post-admission ticket binding on the real Core/Foundation native chain."""
import asyncio
import hashlib
import weakref

import pytest
from amplifier_web.context_inspection import MAX_TEXT_CHARS
from amplifier_web.context_inspection_adapter import ContextInspection
from amplifier_web.execution_events import ExecutionEvents
from test_context_inspection import config, evidence


@pytest.mark.parametrize('mutation', [False, True])
async def test_large_real_native_chain_and_existing_witness_admission_gap(tmp_path, mutation):
    """The passive post-admission ticket, not the stale Work digest, binds budget.

    The Work digest is generated before an awaited admission callback. The
    callback below deliberately mutates a synthetic suffix after final fit; a
    borrowed digest must not turn that into an attributed count.
    """
    from test_pretransport_refit_native import native_case
    session, state = await native_case('stale_visual', selected=True, preparation_context=True)
    home = tmp_path / 'home'
    config(home, recording=False)
    observer = ContextInspection(session.coordinator, tmp_path / 'capture', home)
    events = ExecutionEvents(session.session_id, lambda row: None)
    events.context_inspectors[session.session_id] = observer
    wrapper = session.coordinator.get('providers')['fixture']._execution_provider()
    raw = wrapper.original
    raw.config = {'raw': False}
    wrapper.original = events.instrument_provider(session.session_id, raw)
    text = 'L' * (MAX_TEXT_CHARS + 100)

    async def instructions():
        return text

    await session.coordinator.get('context').set_system_prompt_factory(instructions)
    begin_work = wrapper.delivery.begin_work
    current = {}

    def begin(value, **kwargs):
        attempt = begin_work(value, **kwargs)
        current.update(request=weakref.ref(value), attempt=attempt)
        return attempt

    wrapper.delivery.begin_work = begin

    async def admission(row):
        if mutation:
            value = current['request']()
            system = next(m for m in value.messages if m.role == 'system')
            system.content += 'ADMISSION-MUTATION'
        await asyncio.sleep(0)  # Existing admission boundary can yield.

    events.admission_guard = admission
    try:
        assert await session.execute('Use the large synthetic request, then finish.') == 'Done'
        await observer.drain()
        result = observer.store.read()
        assert len(state.transports) == 2 and len(state.measurements) == 3
        assert all(len(s) > MAX_TEXT_CHARS for s in state.transports)
        header = result['selected']
        assert header['budgetStatus'] == ('request_changed' if mutation else 'captured')
        if mutation:
            assert header['budget'] == {}
        else:
            assert header['limits']['requestInputAllowance'] == 10_000
            assert header['budget']['measurement']['input_tokens'] == 100
            assert header['limits']['reservedOutput'] == 321
        assert header['budgetBinding']['fitTicket']['observed'] is True
        actual = state.transports[-1]
        same = current['attempt']['requestSha256'] == hashlib.sha256(actual.encode()).hexdigest()
        assert same is (not mutation), 'pre-admission witness cannot prove mutable post-admission content'
        assert ('ADMISSION-MUTATION' in actual) is mutation
        evidence('large-native-' + ('admission-mutation' if mutation else 'unchanged'), {
            'boundary': 'actual Core/Foundation/SelectedProvider/SurfaceProvider/ExecutionEvents',
            'requestCharacters': len(actual), 'providerCalls': len(state.transports),
            'budgetCalls': len(state.measurements), 'header': result['selected'],
            'workDigestMatchesActualTransport': same, 'mutationAfterFinalFit': mutation,
            'providerApiCalls': 0, 'passivePostAdmissionTicket': True,
        })
    finally:
        await session.cleanup()
