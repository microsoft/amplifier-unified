"""A new catalog generation is not a replay of a failed shell read."""
import asyncio
from copy import deepcopy
import time

import pytest

from amplifier_web.service import AppError
from amplifier_web.shell_resources import page_value
from test_shell_modules import service
from test_shell_query_owner import held_projector, prepare, snapshot, settle, started


async def test_workspace_change_admits_new_keys_without_replaying_failed_generation(service):
    owner = prepare(service)
    reads = []
    factory = owner.queries.factory

    def fail_first_read(*args, **kwargs):
        projector = factory(*args, **kwargs)
        project = projector.project

        async def controlled(inputs, **options):
            key = options['key']
            reads.append(key)
            if reads.count(key) == 1:
                return {'status': 'retry', 'reason': 'worker_failed'}
            return await project(inputs, **options)

        projector.project = controlled
        return projector

    owner.queries.factory = fail_first_read
    snapshot(service, wanted=('sidebarSearch',))
    await owner.queries.runner
    first = snapshot(service, wanted=('sidebarSearch',))
    assert all(row['pending']['sidebarSearch']['status'] == 'retry' for row in first['instances'].values())
    frozen = deepcopy(first)
    failed_keys = set(owner.queries.failures)
    failed_reads = list(reads)
    before = owner.epochs['workspaces']

    # A real canonical registry write is a different data generation under the
    # same registered client/view. No resource POST or explicit Retry is needed.
    service.state['workspaces'][0]['name'] = 'Renamed registry workspace'
    service._publish_changes(globals={'workspaces'})
    assert owner.epochs['workspaces'] == before + 1
    snapshot(service, wanted=('sidebarSearch',))
    await owner.queries.runner
    changed = snapshot(service, wanted=('sidebarSearch',))
    assert all(row['pending']['sidebarSearch']['status'] == 'retry' for row in changed['instances'].values())
    current = {key for key, failure in owner.queries.failures.items()
               if any(owner.queries._current(item) for item in failure['interests'].values())}
    assert current and current.isdisjoint(failed_keys)
    assert len(reads) == 2 * len(failed_reads) and len(set(reads)) == len(reads)
    assert failed_keys <= owner.queries.failures.keys()
    assert not owner.queries.retries  # worker failures do not get the source-change retry
    with pytest.raises(AppError) as refused:
        owner.queries.retry('browser')
    assert refused.value.status == 429

    # Time alone cannot replay either failed generation. The explicit retry
    # addresses only current interests, then uses the real read-only worker.
    for failure in owner.queries.failures.values():
        failure['until'] = time.monotonic() - 1
    assert snapshot(service, wanted=('sidebarSearch',)) == changed
    assert len(reads) == 2 * len(failed_reads) and owner.queries.runner is None
    owner.queries.retry('browser')
    ready = await settle(service, wanted=('sidebarSearch',))
    assert all(reads.count(key) == 1 for key in failed_reads)
    assert all(reads.count(key) == 2 for key in set(reads) - set(failed_reads))
    assert first == frozen
    with service.clients.bind('browser'):
        from amplifier_web.shell_components import resolved
        client = service.shell.client('browser')
        for instance in resolved(client['composition']):
            if instance['id'] in ready['instances']:
                expected = service.shell.navigation(client, instance, identity='browser', navigation_resources={'sidebarSearch'})
                assert ready['instances'][instance['id']]['resources']['sidebarSearch']['value'] == page_value(expected, 'sidebarSearch')


@pytest.mark.parametrize('resource', ['sidebarSearch', 'sidebarWorkspace'])
async def test_minute_change_cannot_replay_failed_query(service, monkeypatch, resource):
    from amplifier_web import chat_navigation

    now = [1_800_000_000]
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now[0])
    for row in service.state['sessions']:
        row.update(recentActivityAt=now[0] - 86400, navigationActivityAt=now[0] - 86400)
    owner = prepare(service)
    service.clients.records['browser']['view']['navAge'] = '24h'
    reads, allow = [], [False]
    factory = owner.queries.factory

    def controlled_factory(*args, **kwargs):
        projector = factory(*args, **kwargs)
        project = projector.project

        async def controlled(inputs, **options):
            reads.append(inputs['state']['_navigationListClock'])
            if not allow[0]:
                return {'status': 'retry', 'reason': 'worker_failed'}
            return await project(inputs, **options)

        projector.project = controlled
        return projector

    owner.queries.factory = controlled_factory
    snapshot(service, wanted=(resource,))
    await owner.queries.runner
    failed = snapshot(service, wanted=(resource,))
    failed_reads = list(reads)
    failure_count = len(owner.queries.failures)
    fence = deepcopy(owner.queries._fence())
    assert failed_reads and all(clock == now[0] for clock in failed_reads)
    assert failed['instances']['chats']['pending'][resource]['status'] == 'retry'
    for _ in range(2):
        with pytest.raises(AppError) as refused:
            owner.queries.retry('browser')
        assert refused.value.status == 429
        now[0] += 60
        current = snapshot(service, wanted=(resource,))
        assert owner.queries._fence() == fence
        assert owner.queries.runner is None and not owner.queries.jobs
        assert reads == failed_reads and len(owner.queries.failures) == failure_count
        assert current['instances']['chats']['pending'][resource]['status'] == 'retry'
        assert not owner.queries.retries

    # Cooldown permits an explicit action; it is not admission by itself.
    for failure in owner.queries.failures.values():
        failure['until'] = time.monotonic() - 1
    snapshot(service, wanted=(resource,))
    assert owner.queries.runner is None and not owner.queries.jobs
    assert reads == failed_reads and len(owner.queries.failures) == failure_count
    allow[0] = True
    owner.queries.retry('browser')
    ready = await settle(service, wanted=(resource,))
    assert reads == failed_reads + [now[0]] * len(failed_reads)
    field = 'search' if resource == 'sidebarSearch' else 'workspace'
    page = ready['instances']['chats']['resources'][resource]['value']['sidebarNavigation'][field]
    assert page['items'] and all(item['group']['id'] == 'date:1' for item in page['items'])
    assert owner.queries._fence() == fence


@pytest.mark.parametrize('resource', ['sidebarSearch', 'sidebarWorkspace'])
async def test_minute_change_retains_held_same_query_page(service, monkeypatch, resource):
    from amplifier_web import chat_navigation

    now = [1_800_000_000]
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now[0])
    for row in service.state['sessions']:
        row.update(recentActivityAt=now[0] - 86400, navigationActivityAt=now[0] - 86400)
    owner = prepare(service)
    service.clients.records['browser']['view']['navAge'] = '24h'
    first = await settle(service, wanted=(resource,))
    before = deepcopy(first['instances']['chats']['resources'][resource])
    field = 'search' if resource == 'sidebarSearch' else 'workspace'
    assert before['value']['sidebarNavigation'][field]['items']
    assert all(item['group']['id'] == 'date:0' for item in before['value']['sidebarNavigation'][field]['items'])
    await owner.queries.projector.close()
    owner.queries.projector = None
    reads = []

    def controlled_factory(*args, **kwargs):
        projector = held_projector(*args, **kwargs)
        project = projector.project

        async def controlled(inputs, **options):
            reads.append(inputs['state']['_navigationListClock'])
            return await project(inputs, **options)

        projector.project = controlled
        return projector

    owner.queries.factory = controlled_factory
    service.projections.invalidate()
    owner.invalidate()
    pending = snapshot(service, wanted=(resource,))
    assert pending['instances']['chats']['resources'][resource] == before
    await started(service)
    jobs = dict(owner.queries.jobs)
    runner = owner.queries.runner
    now[0] += 60
    later = snapshot(service, wanted=(resource,))['instances']['chats']
    assert later['resources'][resource] == before
    assert later['pending'][resource]['status'] == 'pending'
    assert owner.queries.jobs == jobs and owner.queries.runner is runner
    (service.data_dir / 'query-release').touch()
    ready = (await settle(service, wanted=(resource,)))['instances']['chats']
    page = ready['resources'][resource]['value']['sidebarNavigation'][field]
    assert reads[-1] == now[0]
    assert page['items'] and all(item['group']['id'] == 'date:1' for item in page['items']) and ready['pending'] == {}
    assert first['instances']['chats']['resources'][resource] == before

    # A genuine filter change must still drop incompatible previous coverage.
    client = service.shell.client('browser')
    if resource == 'sidebarSearch':
        client['baselineView']['navRecentView'] = {'navFilter': 'different query'}
    else:
        client['baselineView']['navFilter'] = 'different query'
    service.shell.put('client', 'browser', client)
    changed = snapshot(service, wanted=(resource,), demand=2)['instances']['chats']
    assert resource not in changed['resources']
    assert changed['pending'][resource]['status'] == 'pending'


@pytest.mark.parametrize('resource', ['sidebarSearch', 'workspaceShortcuts', 'pinnedNavigation'])
async def test_clock_refresh_preserves_one_source_change_retry(service, monkeypatch, resource):
    from amplifier_web import chat_navigation

    now = [1_800_000_000]
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now[0])
    owner = prepare(service)
    service.clients.records['browser']['view']['navAge'] = '24h'
    reads = []

    class Changed:
        def __init__(self, *args, **kwargs):
            pass

        async def project(self, inputs, **options):
            reads.append(options['key'])
            return {'status': 'retry', 'reason': 'source_changed'}

        async def close(self):
            pass

    owner.queries.factory = Changed
    snapshot(service, wanted=(resource,))
    await owner.queries.runner
    first_reads = len(reads)
    timers = [value['task'] for value in owner.queries.retries.values()]
    assert first_reads and timers
    now[0] += 60
    snapshot(service, wanted=(resource,))
    assert not owner.queries.jobs and owner.queries.runner is None
    assert len(reads) == first_reads
    assert [value['task'] for value in owner.queries.retries.values()] == timers
    await asyncio.gather(*timers)
    if owner.queries.runner is not None:
        await owner.queries.runner
    assert len(reads) == 2 * first_reads and not owner.queries.retries
    for _ in range(2):
        now[0] += 60
        frame = snapshot(service, wanted=(resource,))
        assert frame['instances']['chats']['pending'][resource]['status'] == 'retry'
        assert not owner.queries.jobs and owner.queries.runner is None
        assert len(reads) == 2 * first_reads and not owner.queries.retries


@pytest.mark.parametrize('resource, field', [('sidebarSearch', 'search'), ('sidebarWorkspace', 'workspace')])
async def test_successful_grouped_pages_refresh_dates_without_age_filter(service, monkeypatch, resource, field):
    from amplifier_web import chat_navigation

    now = [1_800_000_000]
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now[0])
    for row in service.state['sessions']:
        row.update(recentActivityAt=now[0] - 86400, navigationActivityAt=now[0] - 86400)
    owner = prepare(service)
    first = (await settle(service, wanted=(resource,)))['instances']['chats']
    before = deepcopy(first['resources'][resource])
    page = before['value']['sidebarNavigation'][field]
    assert page['scope']['age'] == 'all' and page['items']
    assert {row['group']['id'] for row in page['items']} == {'date:0'}
    now[0] += 60
    pending = snapshot(service, wanted=(resource,))['instances']['chats']
    assert pending['resources'][resource] == before
    assert pending['pending'][resource]['status'] == 'pending'
    current = (await settle(service, wanted=(resource,)))['instances']['chats']
    after = current['resources'][resource]['value']['sidebarNavigation'][field]
    assert [row['id'] for row in after['items']] == [row['id'] for row in page['items']]
    assert {row['group']['id'] for row in after['items']} == {'date:1'}
    assert current['pending'] == {} and not owner.queries.failures
    assert first['resources'][resource] == before
