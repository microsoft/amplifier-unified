"""When the update owner checks by itself: the timed check, and the check at a host start.

The timed check keeps its interval (4 hours unless a person chose another).
A host start adds one check when the last check or attempt was at least 1 hour
old at that moment. A PC that restarts therefore does not wait the rest of an
interval for a release that came out meanwhile.

The real update owner runs here: its tick, its check and its installation
admission. A host start is a new update owner on the state that the last one
saved. The clock of the update owner moves; no saved time is rewritten.
"""
import asyncio
import copy
import time

import pytest

from amplifier_web import app_updates, release_channels, session_files, update_checks, update_sequence, updates
from amplifier_web.app_updates import check as channel_check
from amplifier_web.attention import snapshot
from amplifier_web.host import config as host_config
from amplifier_web.service import AppService
from amplifier_web.updates import (DEFAULT_CHECK_INTERVAL_HOURS, HOST_START_CHECK_AFTER_HOURS, UpdateManager,
                                   work_paused)
from test_pending_app_updates import waiting  # noqa: F401  (fixture)
from test_service import Runtime
import yaml

PROVIDER = {'module': 'provider-anthropic', 'config': {'default_model': 'fixture-model'}}


def providers(*rows, **settings):
    return {'config': {'providers': list(rows)}, **settings}


def update_attention(state):
    return [item for item in snapshot(state)['items']
            if item['id'] == 'updates:current' or item['id'].startswith('source:')]


@pytest.fixture
async def manager(tmp_path, monkeypatch):
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    shared = manager.home / 'shared'
    shared.mkdir()
    monkeypatch.setattr(host_config, 'amplifier_home', lambda: shared)
    monkeypatch.setattr(session_files, 'amplifier_home', lambda: shared)
    manager.save = lambda settings: host_config.write_private(shared / 'settings.yaml', yaml.safe_dump(settings))

    async def application(*, channel):
        assert channel == 'recommended'
        return {'id': 'application', 'kind': 'app', 'status': 'current'}

    manager.installed = 'a' * 40

    async def inventory(**kw):
        return [{'id': 'included', 'kind': 'runtime dependency', 'package': 'amplifier-foundation',
                 'updateTier': 'included', 'label': 'included', 'url': 'https://example.invalid/included',
                 'ref': 'main', 'current': manager.installed, 'status': 'not_checked', 'eligible': True,
                 'appSelection': update_sequence.app_selection(manager.home)['witness']}]

    async def remote(*args, **kw):
        return 'b' * 40 + ' refs/heads/main'

    manager.stages = []
    monkeypatch.setattr(app_updates, 'check', application)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr(updates, 'process', remote)
    monkeypatch.setattr(updates, 'foundation_home', lambda home: home / 'absent')
    manager._storage_last_pass = time.time()
    manager._storage_policy_due = False
    yield manager
    await service.close()

HOUR = 3600
START_LIMIT = HOST_START_CHECK_AFTER_HOURS * HOUR
INTERVAL = DEFAULT_CHECK_INTERVAL_HOURS * HOUR
INSTALLED, MOVED = 'b' * 40, 'a' * 40  # The fixture's remote branch is at 'b' * 40.
APP_ONLY = {'id': 'c' * 32, 'scope': 'app'}  # What "update the application only" saves (UpdateManager.command).
UNRESOLVED = {  # An interrupted component preparation that waits for a person (update_health.pending_preparation).
    'kind': 'ecosystem', 'attemptId': 'a' * 32, 'revision': 'b' * 32,
    'retry': {'mode': 'inspect', 'inputKey': 'retained-configuration'},
    'preparation': {'candidate': 'b' * 32, 'boundary': 'copy-only', 'copySettled': False},
    'terminal': {'phase': 'ecosystem-stage', 'status': 'interrupted', 'attemptId': 'a' * 32}}


@pytest.fixture
def clock(monkeypatch):
    """Move the update owner's clock: forward, or back as a corrected clock does."""
    real, offset = time.time, [0]
    monkeypatch.setattr(updates.time, 'time', lambda: real() + offset[0])

    def later(seconds):
        offset[0] += seconds
    return later


@pytest.fixture
def release_checks(manager, monkeypatch):
    """Each look for a published release, as the application check makes it."""
    calls = []

    async def check(*, channel):
        assert channel == 'recommended'
        calls.append(time.time())
        return {'id': 'application', 'kind': 'app', 'status': 'current'}
    monkeypatch.setattr(app_updates, 'check', check)
    return calls


async def nothing_newer(manager):
    """A host with an AI connection that has just checked and found nothing newer."""
    manager.save(providers(PROVIDER))
    manager.installed = INSTALLED
    await manager.check()
    state = manager.service.state['updates']
    assert (state['phase'], state['available'], state['sequence']['stage']) == ('checked', 0, 'complete')
    return state


@pytest.mark.parametrize("failure", [OSError, TimeoutError])
@pytest.mark.parametrize("previous", ["healthy", "unchecked"])
@pytest.mark.parametrize("trigger", ["start", "timed"])
async def test_offline_background_channel_check_is_quiet_and_retries_soon(
        manager, clock, monkeypatch, failure, previous, trigger):
    if previous == "healthy":
        state = await nothing_newer(manager)
    else:
        state = manager.service.state['updates']
    clock(2 * HOUR if trigger == "start" else INTERVAL)
    owner = await host_start(manager) if trigger == "start" else manager
    # This test owns connectivity, not native health qualification.
    owner._update_health_initial = False
    owner._active_update_evidence = {'setupRecord': True}
    await owner.publish()
    before = copy.deepcopy(state)
    inventory = copy.deepcopy(owner.inventory)
    calls = []
    def offline(*args, **kwargs):
        calls.append(time.time())
        raise failure("Network is unreachable")
    monkeypatch.setattr(app_updates, "check", channel_check)
    monkeypatch.setattr(release_channels, "resolve", offline)
    await owner.tick()
    reason = "timeout" if failure is TimeoutError else "unavailable"
    assert state["checkRetry"]["reason"] == reason
    assert state["checkRetry"]["after"] - state["checkRetry"]["at"] == 600
    assert state.get("application") == before.get("application")
    assert state.get("items") == before.get("items")
    assert state.get("sequence") == before.get("sequence", {})
    assert state.get("lastCheck") == before.get("lastCheck")
    assert owner.inventory == inventory
    assert not state["currentStatus"]["actionRequired"]
    assert not update_attention(owner.service.state)
    for _ in range(3):
        await owner.tick()
    assert len(calls) == 1 and owner.check_due() is None
    clock(599)
    await owner.tick()
    assert len(calls) == 1
    clock(2)
    await owner.tick()
    assert len(calls) == 2  # Still offline: one bounded retry, not a tight loop.
    assert owner.check_due() is None
    # Recovery uses the same owner and clears the backoff.
    async def current(*, channel):
        return {"id": "application", "kind": "app", "status": "current"}
    monkeypatch.setattr(app_updates, "check", current)
    owner.installed = INSTALLED
    clock(601)
    await owner.tick()
    assert state["checkRetry"] is None
    assert state["application"]["status"] == "current"
    assert owner.check_due() is None


@pytest.mark.parametrize("failure,automatic", [
    (OSError, False), (TimeoutError, False), (ValueError, False), (ValueError, True)])
async def test_manual_offline_and_any_invalid_channel_response_still_need_attention(
        manager, monkeypatch, failure, automatic):
    state = await nothing_newer(manager)
    state["checkRetry"] = {"after": time.time() + 600, "at": time.time(), "reason": "unavailable"}
    def unavailable(*args, **kwargs):
        raise failure("Cannot read the channel")
    monkeypatch.setattr(app_updates, "check", channel_check)
    monkeypatch.setattr(release_channels, "resolve", unavailable)
    await manager.check(automatic=automatic)
    assert state["application"]["status"] == "check_failed"
    assert state["application"]["checkReason"] == {
        OSError: "unavailable", TimeoutError: "timeout", ValueError: "invalid_response"}[failure]
    assert state["currentStatus"]["actionRequired"]
    assert update_attention(manager.service.state)
    assert state["checkRetry"] is None


async def test_quiet_retry_survives_owner_restart_and_respects_automatic_checks_off(manager, clock):
    state = manager.service.state['updates']
    state['lastAttempt'] = time.time()
    retry = {'at': time.time(), 'after': time.time() + 600, 'reason': 'unavailable'}
    state['checkRetry'] = dict(retry)
    new = await host_start(manager)
    assert state['checkRetry'] == retry and new.check_due() is None
    clock(601)
    new.service.state['settings']['updates']['autoCheck'] = False
    assert new.check_due() is None
    new.service.state['settings']['updates']['autoCheck'] = True
    assert new.check_due() == 'timed'


@pytest.mark.parametrize("failure", [OSError, TimeoutError])
async def test_background_retry_preserves_existing_manual_failure_and_component_checks(
        manager, monkeypatch, failure):
    await nothing_newer(manager)
    def offline(*args, **kwargs):
        raise failure("Offline")
    monkeypatch.setattr(app_updates, "check", channel_check)
    monkeypatch.setattr(release_channels, "resolve", offline)
    await manager.check()  # The person must see this failure immediately.
    inventory = []
    original = manager.inventory_sources
    async def checked(**kwargs):
        inventory.append(kwargs)
        return await original(**kwargs)
    monkeypatch.setattr(manager, "inventory_sources", checked)
    await manager.check(automatic=True)
    state = manager.service.state['updates']
    assert state["application"]["status"] == "check_failed"
    assert state["checkRetry"]["after"] - state["checkRetry"]["at"] == 600
    assert inventory == [{"indexed": True}]
    assert state["currentStatus"]["actionRequired"]


async def test_quiet_retry_does_not_reuse_cached_availability_from_before_offline_start(
        manager, clock, monkeypatch):
    calls, online = [], [True]
    async def read():
        calls.append(time.time())
        if not online[0]:
            raise OSError('Offline')
        return {'status': 'current'}
    async def check(*, channel):
        try:
            result = await update_checks.cached(['fixture-channel'], read)
            return {'id': 'application', 'kind': 'app', **result}
        except OSError:
            return {'id': 'application', 'kind': 'app', 'status': 'check_failed',
                    'checkStage': 'release_metadata', 'checkReason': 'unavailable'}
    monkeypatch.setattr(app_updates, 'check', check)
    await nothing_newer(manager)  # A still-young success is in this owner's cache.
    clock(2 * HOUR)
    online[0] = False
    await manager.check(fresh=True, automatic=True)
    assert manager.service.state['updates']['checkRetry'] and len(calls) == 2
    clock(601)
    await manager.check(fresh=False, automatic=True)
    assert len(calls) == 3


async def host_start(manager):
    """The old update owner stops. A new one reads the state that it saved."""
    await manager.close()
    new = UpdateManager(manager.service)
    manager.service.update_manager = new
    for name in ('inventory_sources',):  # The fixture's inventory.
        setattr(new, name, getattr(manager, name))
    new._storage_last_pass, new._storage_policy_due = time.time(), False
    return new


def requests(owner):
    """The checks that the owner asks for, with their options."""
    seen, real = [], owner.check

    async def check(**options):
        seen.append(options)
        return await real(**options)
    owner.check = check
    return seen


@pytest.mark.parametrize('age', [START_LIMIT, START_LIMIT + 60, 2 * HOUR, INTERVAL - 60, INTERVAL + 60, 3 * INTERVAL])
async def test_a_host_start_checks_once_when_the_last_check_was_older_than_the_limit(manager, clock, release_checks, age):
    """Also after more than the interval: the check at a start is a start check, and it asks again."""
    await nothing_newer(manager)
    checks = len(release_checks)
    clock(age)
    new = await host_start(manager)
    asked = requests(new)
    await new.tick()
    assert len(release_checks) == checks + 1
    # It asks again: the answers saved for the timed interval are not reused.
    assert asked == [{'fresh': True, 'automatic': True}]
    state = manager.service.state['updates']
    assert state['lastCheck'] >= new._host_started and state['phase'] == 'checked'
    for _ in range(3):
        await new.tick()
    assert len(release_checks) == checks + 1 and len(asked) == 1


@pytest.mark.parametrize('age', [60, START_LIMIT - 60])
async def test_a_host_start_with_a_younger_last_check_starts_none(manager, clock, release_checks, age):
    await nothing_newer(manager)
    checks = len(release_checks)
    clock(age)
    new = await host_start(manager)
    for _ in range(3):
        await new.tick()
    assert len(release_checks) == checks
    # The start does not shorten the interval: the host later checks on time, as before.
    clock(INTERVAL - age - 60)
    await new.tick()
    assert len(release_checks) == checks
    asked = requests(new)
    clock(120)
    await new.tick()
    assert len(release_checks) == checks + 1 and asked == [{'fresh': False, 'automatic': True}]


async def test_a_running_host_keeps_its_timed_interval(manager, clock, release_checks):
    await nothing_newer(manager)
    checks = len(release_checks)
    asked = requests(manager)
    clock(INTERVAL - 60)
    await manager.tick()
    assert len(release_checks) == checks and asked == []
    clock(120)
    await manager.tick()
    assert len(release_checks) == checks + 1 and asked == [{'fresh': False, 'automatic': True}]


async def test_a_host_start_checks_nothing_when_automatic_checks_are_off(manager, clock, release_checks):
    await nothing_newer(manager)
    manager.service.state['settings']['updates']['autoCheck'] = False
    checks = len(release_checks)
    clock(2 * HOUR)
    new = await host_start(manager)
    for _ in range(3):
        await new.tick()
    assert len(release_checks) == checks


@pytest.mark.parametrize('ahead', [0, 2 * HOUR])
async def test_a_persons_own_check_after_the_start_is_the_check(manager, clock, release_checks, ahead):
    """Also when the clock was ahead at the host start and is corrected before the person checks."""
    await nothing_newer(manager)
    clock(2 * HOUR + ahead)
    new = await host_start(manager)
    clock(-ahead)
    await new.check()
    checks = len(release_checks)
    for _ in range(3):
        await new.tick()
    assert len(release_checks) == checks and new.check_due() is None


async def test_a_clock_that_is_set_back_brings_no_second_start_check(manager, clock, release_checks):
    """A PC whose clock was hours ahead when the host started, and is corrected after that."""
    await nothing_newer(manager)
    clock(3 * HOUR)
    new = await host_start(manager)
    clock(-2 * HOUR)  # Corrected. The last check is 1 hour old now, and the start is 2 hours ahead.
    checks = len(release_checks)
    asked = requests(new)
    for _ in range(4):
        await new.tick()
    # The one check ended the start reason. The saved times alone would name it again on every pass.
    assert asked == [{'fresh': True, 'automatic': True}] and len(release_checks) == checks + 1
    assert new._host_started - manager.service.state['updates']['lastCheck'] >= START_LIMIT
    assert new.check_due() is None


async def test_a_check_that_is_refused_does_not_end_the_start_reason(manager, clock, release_checks):
    state = await nothing_newer(manager)
    clock(2 * HOUR)
    new = await host_start(manager)
    checks = len(release_checks)
    state['pendingRelease'] = 'f' * 32  # A prepared component update waits for its activation: no check is admitted.
    await new.check()
    assert len(release_checks) == checks and new.check_due() == 'start'
    state['pendingRelease'] = None
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'fresh': True, 'automatic': True}] and len(release_checks) == checks + 1


class Lock(asyncio.Lock):
    """The owner's lock, which also tells when someone asks for it."""
    def __init__(self):
        super().__init__()
        self.asked = asyncio.Event()

    async def acquire(self):
        self.asked.set()
        return await super().acquire()


async def test_a_check_that_is_refused_at_the_owners_lock_does_not_end_the_start_reason(manager, clock, release_checks):
    """The admission can change while a check waits for the lock. The check then asks it again and is refused."""
    state = await nothing_newer(manager)
    clock(2 * HOUR)
    new = await host_start(manager)
    checks = len(release_checks)
    new.lock = Lock()
    await new.lock.acquire()  # Another operation of the owner works.
    new.lock.asked.clear()
    check = asyncio.create_task(new.check())
    try:
        await asyncio.wait_for(new.lock.asked.wait(), 10)  # The check passed its first admission and waits.
        state['pendingRelease'] = 'f' * 32  # That operation prepared a component update.
    except BaseException:
        await new.close()  # The wait failed. The owner cancels its check; nothing runs on after this case.
        raise
    finally:
        new.lock.release()  # Also when the wait fails: the check must not stay behind the lock.
    await check
    assert len(release_checks) == checks and state.get('lastAttempt', 0) < new._host_started
    assert new.check_due() == 'start'
    state['pendingRelease'] = None
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'fresh': True, 'automatic': True}] and len(release_checks) == checks + 1


async def test_a_start_check_runs_where_a_person_asked_for_the_application_alone(manager, clock, release_checks):
    """The saved intent of an earlier 'update the application only' request. Nothing is staged."""
    state = await nothing_newer(manager)
    clock(2 * HOUR)
    new = await host_start(manager)
    state['applicationIntent'] = dict(APP_ONLY)
    checks = len(release_checks)
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'fresh': True, 'automatic': True}] and len(release_checks) == checks + 1


async def test_a_start_check_while_a_component_preparation_is_unresolved_checks_the_application_only(
        manager, clock, release_checks):
    """An interrupted preparation waits for a person. The start check looks for a release and replays nothing."""
    state = await nothing_newer(manager)
    manager.installed = MOVED  # A component has a newer revision. It must not be prepared here.
    clock(2 * HOUR)
    new = await host_start(manager)
    new.diagnostics.state['componentPreparation'] = copy.deepcopy(UNRESOLVED)
    checks = len(release_checks)
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'tier': 'application', 'fresh': True, 'automatic': True}]
    assert len(release_checks) == checks + 1 and manager.stages == []
    assert state['lastAttempt'] >= new._host_started


@pytest.mark.parametrize('place', ['application-alone', 'unresolved-preparation'])
async def test_a_timed_check_does_not_ask_again_at_these_places_too(manager, clock, release_checks, place):
    """Only a start check asks again. A timed check leaves reuse to the saved answers' own rule, as before.

    The case holds what the owner asks for (fresh=False). It does not observe a saved answer in use.
    """
    state = await nothing_newer(manager)
    if place == 'application-alone':
        state['applicationIntent'] = dict(APP_ONLY)
        expected = {'fresh': False, 'automatic': True}
    else:
        manager.diagnostics.state['componentPreparation'] = copy.deepcopy(UNRESOLVED)
        expected = {'tier': 'application', 'fresh': False, 'automatic': True}
    checks = len(release_checks)
    asked = requests(manager)
    clock(INTERVAL - 60)
    await manager.tick()
    assert asked == [] and len(release_checks) == checks
    clock(120)
    for _ in range(3):
        await manager.tick()
    assert asked == [expected] and len(release_checks) == checks + 1


@pytest.mark.parametrize('ahead', [0, 2 * HOUR])
async def test_a_sequence_that_waits_for_its_next_check_at_a_host_start_runs_first_and_is_the_start_check(
        manager, clock, release_checks, ahead):
    """The continuation is admitted, so it ends the start reason. It looks at components only.

    Also with a clock that was ahead at the host start: the end is the owner's fact, not the saved time.
    """
    state = await nothing_newer(manager)
    await manager.publish(phase='installed',
                          sequence={**state['sequence'], 'stage': 'included', 'nextStage': 'other', 'install': False})
    clock(2 * HOUR + ahead)
    new = await host_start(manager)
    clock(-ahead)
    assert new.check_due() == 'start'
    checks = len(release_checks)
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'tier': 'other', 'install': False, 'fresh': True, 'automatic': True}]
    assert len(release_checks) == checks and new.check_due() is None
    assert state['sequence']['stage'] == 'complete'
    # The check was made after the start. With the corrected clock its saved time is before the start time.
    assert state['lastCheck'] >= new._host_started - ahead
    assert (new._host_started - state['lastCheck'] >= START_LIMIT) == bool(ahead)


async def test_a_sequence_that_has_begun_continues_with_automatic_checks_off(manager, clock, release_checks):
    """Automatic checks off stops the checks that time causes. It does not stop a sequence in the middle."""
    state = await nothing_newer(manager)
    await manager.publish(phase='installed',
                          sequence={**state['sequence'], 'stage': 'included', 'nextStage': 'other', 'install': False})
    manager.service.state['settings']['updates']['autoCheck'] = False
    clock(2 * HOUR)
    new = await host_start(manager)
    assert new._host_started - state['lastCheck'] >= START_LIMIT  # A start check would be due.
    assert new.check_due() is None
    checks = len(release_checks)
    asked = requests(new)
    for _ in range(3):
        await new.tick()
    assert asked == [{'tier': 'other', 'install': False, 'fresh': True, 'automatic': True}]
    assert len(release_checks) == checks and state['sequence']['stage'] == 'complete'


@pytest.mark.parametrize('failure', ['raises', 'reports'])
async def test_a_start_check_that_fails_is_not_repeated_and_the_next_check_is_one_interval_later(
        manager, clock, monkeypatch, failure):
    """Unclassified failures still follow the ordinary interval.

    'reports': the look for a release reports a failure without a transient connectivity reason.
    'raises': an error inside the check itself. The owner then publishes the phase 'error'.
    """
    state = await nothing_newer(manager)
    clock(2 * HOUR)
    new = await host_start(manager)
    looks = []

    async def no_network(*, channel):
        assert channel == 'recommended'
        looks.append(time.time())
        if failure == 'raises':
            raise RuntimeError('Unexpected failure inside the check')
        return {'id': 'application', 'kind': 'app', 'status': 'check_failed'}
    monkeypatch.setattr(app_updates, 'check', no_network)
    asked = requests(new)
    for _ in range(4):
        await new.tick()
    assert asked == [{'fresh': True, 'automatic': True}] and len(looks) == 1
    assert state['lastAttempt'] >= new._host_started and new.check_due() is None
    if failure == 'raises':
        assert state['phase'] == 'error'
    else:  # The component part of the check still ran. The failed look is in the application's row.
        assert state['application']['status'] == 'check_failed'
    clock(INTERVAL - 60)  # Before this rule the timed check was due 2 hours after the start.
    await new.tick()
    assert len(asked) == 1 and len(looks) == 1
    clock(120)
    for _ in range(3):
        await new.tick()
    assert asked[1:] == [{'fresh': False, 'automatic': True}] and len(looks) == 2


@pytest.mark.parametrize('keep_up_to_date', [True, False])
async def test_a_start_check_finds_a_release_that_came_out_meanwhile(manager, clock, monkeypatch, keep_up_to_date):
    """The restart of journey 2: a newer release existed, and the last check was 66 minutes old."""
    published = {'status': 'current'}

    async def check(*, channel):
        assert channel == 'recommended'
        async def lookup():
            return dict(published)
        return {'id': 'application', 'kind': 'app', **await update_checks.cached(['fixture-release'], lookup)}
    monkeypatch.setattr(app_updates, 'check', check)
    state = await nothing_newer(manager)  # This check saved the answer "current" for the interval.
    published.update(status='update', latest='v99.0.0', revision='c' * 40, canInstall=True)
    clock(66 * 60)
    new = await host_start(manager)
    started = []

    async def app():
        started.append('application update')
    new.app = app
    manager.service.state['settings']['updates']['autoInstall'] = keep_up_to_date
    await new.tick()
    assert state['appAvailable'] is True and state['application']['latest'] == 'v99.0.0'
    assert (state['phase'], state['available']) == ('available', 1)
    # With "Keep Amplifier up to date" on, the update starts with no click.
    assert started == (['application update'] if keep_up_to_date else [])


@pytest.mark.parametrize('intent', [None, APP_ONLY])
async def test_a_start_check_does_not_interrupt_running_work(waiting, intent):
    """A staged application update, a chat that works, and a last check that is 2 hours old."""
    w = waiting
    w.service.state['settings']['updates']['intervalHours'] = DEFAULT_CHECK_INTERVAL_HOURS
    if intent:  # The person asked for the application alone, as the 'app' action saves it.
        w.state.update(applicationIntent=dict(intent), pendingApp={**w.state['pendingApp'], 'updateIntent': dict(intent)})
    assert time.time() - w.state['lastCheck'] < INTERVAL and w.manager.check_due() == 'start'  # No timed check is due.
    await w.manager.tick()
    assert w.checks == 1 and w.state['pendingApp']['revision'] == 'b' * 40  # It found the newest release.
    assert not w.promotions and not w.restarts and not work_paused(w.service.state)
    assert w.service._session()['status'] == 'working'
    w.service._session()['status'] = 'idle'
    await w.manager.tick()
    assert [restart['version'] for restart in w.restarts] == ['99.0.1']
