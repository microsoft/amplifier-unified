from copy import deepcopy
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from amplifier_web import __version__, app_updates, update_readiness
from test_update_readiness import ATTEMPT, REVISION, TARGET, HeldOwner, health, listener, make_manager


def successor_manager(tmp_path, monkeypatch):
    old_app={'name':'amplifier-unified','version':'0.0.1','url':app_updates.SOURCE,'revision':'e'*40}
    target={**TARGET,'version':old_app['version'],'revision':old_app['revision'],
        'qualification':{'app':old_app,'extras':['tui'],'dependencyDigest':'f'*64}}
    failure={'kind':'application','phase':'restart-readiness','status':'failed',
        'attemptId':ATTEMPT,'revision':old_app['revision'],'errorType':'TimeoutError'}
    service,manager=make_manager(tmp_path,monkeypatch,state={'phase':'activating',
        'pendingRestart':target,'diagnostics':{'lastFailure':failure,'events':[failure]},
        'sequence':{'stage':'application','install':True}})
    app={**old_app,'version':__version__,'revision':REVISION}
    monkeypatch.setattr('amplifier_web.app_features.running_application',lambda _:deepcopy(app))
    monkeypatch.setattr(app_updates,'installed_extras',lambda:['tui'])
    monkeypatch.setattr(app_updates.components,'installed_graph',lambda:[deepcopy(app)])
    calls=[]
    async def github_read(path, **kwargs):
        calls.append(('github_read', path))
        assert path == f'repos/{app_updates.REPOSITORY}/releases/tags/v{__version__}'
        return json.dumps({'tag_name':'v'+__version__,'draft':False,'prerelease':False})
    monkeypatch.setattr(app_updates,'github_read',github_read)
    async def process(*args,**kwargs):
        calls.append(args)
        if args[0]=='git':return REVISION+'\trefs/tags/v'+__version__
        assert args[1:4]==('-I','-c',app_updates.PROBE) and args[4:]==('tui',)
        return 'AMPLIFIER_UPDATE_PROBE='+json.dumps({'ok':True,'isolated':True,'stage':'complete','version':__version__})
    monkeypatch.setattr(app_updates,'process',process)
    return service,manager,target,failure,calls,process


async def test_healthy_published_successor_retires_old_restart_and_continues_components(tmp_path,monkeypatch):
    service,manager,target,failure,calls,_=successor_manager(tmp_path,monkeypatch)
    try:
        successor=await update_readiness.qualify_successor(manager,target)
        assert successor and service.state['updates']['pendingRestart']==target
        assert await update_readiness.confirm_readiness(manager,health(manager),expected=target,successor=successor)
        state=service.state['updates']
        assert not manager.awaiting_restart() and state['pendingRestart'] is None and state['phase']=='installed'
        assert state['diagnostics']['lastFailure']==failure
        assert state['diagnostics']['latest']['phase']=='restart-superseded'
        assert not any(e['phase']=='restart-ack' for e in state['diagnostics']['events'])
        assert state['reconciliation']['version']==__version__
        assert state['reconciliation']['revision']==REVISION
        assert state['reconciliation']['supersedes']['version']=='0.0.1'
        assert state['application']['latest']=='v'+__version__
        assert state['sequence']['nextStage']=='included' and state['sequence']['install'] is True
        assert len(calls)==3
    finally:
        await service.close()


@pytest.mark.parametrize('broken',['unpublished','wrong_tag','draft','prerelease','wrong_revision','bad_probe','lost_extra','changed_graph','replacement','feature'])
async def test_unverified_or_ineligible_successor_keeps_pending_restart(tmp_path,monkeypatch,broken):
    service,manager,target,failure,calls,original=successor_manager(tmp_path,monkeypatch)
    if broken=='lost_extra':monkeypatch.setattr(app_updates,'installed_extras',lambda:[])
    if broken=='replacement':service.state['updates']['pendingReplacement']={'unqualified':True}
    if broken=='feature':target['featureSelection']={'kind':'add-feature'}
    original_metadata = app_updates.github_read
    async def metadata(*args, **kwargs):
        if broken=='unpublished':raise RuntimeError('release unavailable')
        if broken in {'wrong_tag','draft','prerelease'}:
            return json.dumps({'tag_name':'v0.0.2' if broken=='wrong_tag' else 'v'+__version__,
                'draft':broken=='draft','prerelease':broken=='prerelease'})
        return await original_metadata(*args, **kwargs)
    monkeypatch.setattr(app_updates,'github_read',metadata)
    async def process(*args,**kwargs):
        if args[0]=='git' and broken=='wrong_revision':return 'f'*40+'\trefs/tags/v'+__version__
        if '-I' in args:
            if broken=='bad_probe':return 'AMPLIFIER_UPDATE_PROBE={"ok":false}'
            if broken=='changed_graph':monkeypatch.setattr(app_updates.components,'installed_graph',lambda:[])
        return await original(*args,**kwargs)
    monkeypatch.setattr(app_updates,'process',process)
    try:
        assert await update_readiness.qualify_successor(manager,target) is None
        assert service.state['updates']['pendingRestart']['attemptId']==ATTEMPT
        assert manager.awaiting_restart()
        assert not any(e['phase'] in {'restart-ack','restart-superseded'} for e in manager.diagnostics.state['events'])
    finally:
        await service.close()


@pytest.mark.parametrize('changed',['health','attempt','graph'])
async def test_qualification_cannot_clear_changed_receipt_packages_or_another_listener(tmp_path,monkeypatch,changed):
    service,manager,target,_,_,_=successor_manager(tmp_path,monkeypatch)
    try:
        successor=await update_readiness.qualify_successor(manager,target)
        response=health(manager)
        if changed=='health':response['instanceId']='f'*32
        if changed=='attempt':service.state['updates']['pendingRestart']['attemptId']='f'*32
        if changed=='graph':monkeypatch.setattr(app_updates.components,'installed_graph',lambda:[])
        assert not await update_readiness.confirm_readiness(manager,response,expected=target,successor=successor)
        assert manager.awaiting_restart()
    finally:
        await service.close()


async def test_startup_qualifies_once_and_confirms_the_actual_listener(tmp_path,monkeypatch):
    from aiohttp import web
    service,manager,target,failure,calls,_=successor_manager(tmp_path,monkeypatch)
    async def handle(request):return web.json_response(health(manager))
    runner,site,sock=await listener(manager,handle)
    await site.start()
    try:
        await update_readiness.wait_for_readiness(manager,'fixture-token',timeout=.2,interval=.01)
        assert not manager.awaiting_restart()
        assert len(calls)==3
        assert manager.diagnostics.state['lastFailure']==failure
        assert manager.diagnostics.state['latest']['phase']=='restart-superseded'
    finally:
        await runner.cleanup();sock.close();await service.close()


@pytest.mark.parametrize('finish', ['ready', 'timeout', 'cancel', 'changed-target'])
async def test_cold_successor_provenance_keeps_host_responsive_and_cannot_confirm_late(
        tmp_path, monkeypatch, finish):
    from aiohttp import web, ClientSession, ClientTimeout
    from amplifier_web import app_features

    service, manager, target, failure, calls, _ = successor_manager(tmp_path, monkeypatch)
    original = app_features.running_application
    cold = HeldOwner(original(manager), questions=1)
    completed = threading.Event()

    def running_application(manager):
        if cold.on_loop:
            return original(manager)  # Later comparisons reuse the observed payload.
        try:
            return cold(manager.home)
        finally:
            completed.set()

    monkeypatch.setattr(app_features, 'running_application', running_application)

    async def handle(request):
        return web.json_response(health(manager))

    runner, site, sock = await listener(manager, handle)
    await site.start()
    task = asyncio.create_task(update_readiness.wait_for_readiness(
        manager, 'fixture-token', timeout=.5 if finish in {'timeout', 'changed-target'} else 5,
        interval=.01))
    try:
        await cold.started(0)
        async with ClientSession(timeout=ClientTimeout(total=1)) as outside:
            async with outside.get(f'http://127.0.0.1:{service.port}/api/health') as response:
                assert response.status == 200 and (await response.json())['ok'] is True
        # The catalog's inclusive startup timing must not mean it owns this
        # unrelated installed-package read. Its own refresh can still finish.
        await asyncio.wait_for(service.history.refresh_catalog(force=False), 1)
        assert not service.state['sharedHistory']['loading']
        assert service.state['updates']['pendingRestart'] == target
        assert not calls  # No metadata or import probe precedes the installed proof.
        if finish == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif finish == 'timeout':
            await asyncio.wait_for(task, 1)
        else:
            if finish == 'changed-target':
                service.state['updates']['pendingRestart'] = {**target, 'attemptId': '9' * 32}
            cold.go()
            await asyncio.wait_for(task, 2)
        if finish == 'ready':
            assert service.state['updates']['pendingRestart'] is None
            assert manager.diagnostics.state['latest']['phase'] == 'restart-superseded'
            assert manager.diagnostics.state['lastFailure'] == failure
            assert len(calls) == 3
        else:
            expected = {**target, 'attemptId': '9' * 32} if finish == 'changed-target' else target
            assert service.state['updates']['pendingRestart'] == expected
            assert not any(event['phase'] in {'restart-ack', 'restart-superseded'}
                           for event in manager.diagnostics.state['events'])
            if finish != 'changed-target':
                assert not calls
                latest = manager.diagnostics.state['latest']
                assert latest['phase'] == 'restart-readiness'
                assert latest['status'] == ('interrupted' if finish == 'cancel' else 'failed')
                assert latest['errorType'] == ('CancelledError' if finish == 'cancel' else 'TimeoutError')
                if finish == 'cancel':
                    assert manager.diagnostics.state['lastFailure'] == failure
                else:
                    assert manager.diagnostics.state['lastFailure'] == latest
        before = deepcopy(service.state['updates'])
        cold.go()
        assert await asyncio.to_thread(completed.wait, 1)
        await asyncio.sleep(.01)
        assert service.state['updates'] == before  # A late read has no continuation.
    finally:
        cold.go()
        task.cancel();await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup();sock.close();await service.close()


@pytest.mark.parametrize('schema', [1, 2])
@pytest.mark.parametrize('broken', [None, 'unpublished', 'source', 'platform', 'version',
                                   'runtime', 'graph', 'probe', 'changed-delivery', 'replacement'])
async def test_composed_install_supersedes_old_restart_only_with_exact_public_inputs(
        tmp_path, monkeypatch, broken, schema):
    """A normal repair can replace an old complete ZIP with a split release.

    Qualification must read that installed version's immutable recipe, even if
    the update channel has advanced, and preserve the original failed attempt.
    """
    from amplifier_web import consumer_updates, release_channels
    from test_release_channels import native_recipe, recipe

    service, manager, target, failure, _, _ = successor_manager(tmp_path, monkeypatch)
    platform = 'windows-x86_64'
    target['qualification']['consumerBundle'] = {
        'url': f'{app_updates.SOURCE}/releases/download/v0.0.1/amplifier-unified-0.0.1-{platform}.zip',
        'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': platform}
    service.state['updates']['pendingRestart'] = deepcopy(target)
    selected = {**recipe(__version__), 'revision': REVISION, 'target': platform, 'schemaVersion': schema}
    if schema == 2:
        selected['native'] = native_recipe()['native']
    current = release_channels.delivery({'recipe': selected})
    published = deepcopy(selected)
    if broken in {'source', 'platform', 'version'}:
        key, value = {'source': ('revision', 'f' * 40),
                      'platform': ('target', 'linux-aarch64'),
                      'version': ('version', '0.0.2')}[broken]
        published[key] = value
    if broken == 'runtime':
        published['runtime']['sha256'] = '3' * 64
    if broken == 'replacement':
        service.state['updates']['pendingReplacement'] = {'unqualified': True}
    monkeypatch.setattr(consumer_updates, 'running_runtime',
        lambda *_: SimpleNamespace(manifest={'target': platform}))
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda *_: deepcopy(current))
    metadata, reads, probes = [], [], []
    owner_thread = threading.get_ident()

    async def github_read(path, **kwargs):
        metadata.append(path)
        if path == f'repos/{app_updates.REPOSITORY}/releases/tags/v{__version__}':
            return json.dumps({'tag_name': 'v' + __version__, 'draft': False, 'prerelease': False})
        assert path == f'repos/{app_updates.REPOSITORY}/git/ref/tags/v{__version__}'
        return json.dumps({'object': {'type': 'commit', 'sha': REVISION}})

    def read_public(url):
        reads.append(url)
        assert threading.get_ident() != owner_thread
        suffix = f'-{selected["sequence"]}' if schema == 2 else ''
        assert url == (f'{app_updates.SOURCE}/releases/download/v{__version__}/'
                       f'amplifier-release-{__version__}-{platform}{suffix}.json')
        if broken == 'unpublished':
            raise OSError('recipe unavailable')
        return json.dumps(published).encode()

    async def process(*args, **kwargs):
        probes.append(args)
        assert args[1:5] == ('-B', '-I', '-c', app_updates.PROBE)
        assert args[5:] == ('tui',)
        if broken == 'graph':
            monkeypatch.setattr(app_updates.components, 'installed_graph', lambda: [])
        if broken == 'changed-delivery':
            current['recipe']['runtime']['sha256'] = '4' * 64
        return 'AMPLIFIER_UPDATE_PROBE=' + json.dumps({
            'ok': broken != 'probe', 'isolated': True, 'stage': 'complete', 'version': __version__})

    monkeypatch.setattr(app_updates, 'github_read', github_read)
    monkeypatch.setattr(app_updates, 'process', process)
    monkeypatch.setattr(release_channels, 'read_public', read_public)
    original = deepcopy(service.state['updates'])
    try:
        successor = await update_readiness.qualify_successor(manager, target)
        assert service.state['updates']['pendingRestart'] == target
        if broken:
            assert successor is None
            assert manager.awaiting_restart()
            assert service.state['updates'].get('pendingReplacement') == original.get('pendingReplacement')
            assert not any(e['phase'] in {'restart-ack', 'restart-superseded'}
                           for e in manager.diagnostics.state['events'])
        else:
            assert successor['qualification']['consumerBundle'] == current
            assert len(metadata) == 2 and len(reads) == 1 and len(probes) == 1
            assert await update_readiness.confirm_readiness(
                manager, health(manager), expected=target, successor=successor)
            state = service.state['updates']
            assert state['pendingRestart'] is None and not manager.awaiting_restart()
            assert state['diagnostics']['lastFailure'] == failure
            assert state['diagnostics']['latest']['phase'] == 'restart-superseded'
            assert state['sequence']['nextStage'] == 'included'
            assert not any(e['phase'] == 'restart-ack' for e in state['diagnostics']['events'])
    finally:
        await service.close()
