"""Current-host regressions: maintenance and failed app replacement must admit work."""
import copy
import pytest
from amplifier_web.service import AppService
from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_retention import DEFAULT_RETENTION
from amplifier_web.management import Management
from amplifier_web.updates import UpdateManager
from amplifier_web import app_updates, updates
from test_app_updates import prepared_activation

@pytest.mark.parametrize('locked',[False,True])
async def test_repair_preserves_project_and_live_runtime(tmp_path,monkeypatch,locked):
    runtime=RuntimeManager()
    service=AppService(tmp_path/'app',runtime,workspace=tmp_path)
    manager=Management(service);service.management=manager;service.update_manager=UpdateManager(service)
    command=['/fixture/uv','run',*(['--locked'] if locked else []),'--project','/fixture/project','--python','3.13','python','/fixture/worker.py']
    monkeypatch.setattr(RuntimeManager,'_command',lambda self,*args,**kwargs:list(command))
    calls=[]
    async def process(*args,**kwargs):calls.append(args);return ''
    monkeypatch.setattr(updates,'process',process)
    try:
        await manager.perform('maintenance.repair',{})
        assert calls==[('/fixture/uv','sync',*(('--locked',) if locked else ()), '--project','/fixture/project','--python','3.13','--reinstall')]
        assert not service.runtime._closed
    finally:await service.close()

async def test_dependency_repair_uses_the_explicit_active_component_generation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web import host_dependencies, runtime_environment

    service = AppService(tmp_path / 'app', RuntimeManager(), workspace=tmp_path)
    manager = Management(service)
    service.management = manager
    service.update_manager = UpdateManager(service)
    generation = 'a' * 32
    project = tmp_path / 'selected-component-project'
    monkeypatch.setattr(updates, 'active_release', lambda home: {'current': generation})
    monkeypatch.setattr(RuntimeManager, '_consumer_runtime',
                        lambda self, *args, **kwargs: SimpleNamespace(python='/installed/python'))
    monkeypatch.setattr(host_dependencies, 'require_uv', lambda: '/fixture/uv')
    prepared = []
    def prepare(home, selected):
        prepared.append((home, selected))
        return project
    monkeypatch.setattr(runtime_environment, 'prepare_project', prepare)
    monkeypatch.setattr(runtime_environment, 'receipt_directory', lambda home, selected: project)
    calls = []
    async def process(*args, **kwargs):
        calls.append(args)
        return ''
    monkeypatch.setattr(updates, 'process', process)
    try:
        await manager.perform('maintenance.repair', {})
        assert prepared == [(service.data_dir, generation)]
        assert calls == [('/fixture/uv', 'sync', '--project', str(project),
                          '--python', '3.13', '--reinstall')]
        assert not service.runtime._closed
    finally:
        await service.close()

async def test_settings_reset_keeps_runtime_available_with_defaults(tmp_path):
    runtime=RuntimeManager(retention={**DEFAULT_RETENTION,'max_warm_workers':0})
    service=AppService(tmp_path/'app',runtime,workspace=tmp_path)
    manager=Management(service);service.management=manager;service.update_manager=UpdateManager(service)
    try:
        await manager.perform('maintenance.reset',{'parts':['settings'],'apply':True,'confirmation':'RESET'})
        assert not service.runtime._closed
        assert service.runtime.retention.settings==DEFAULT_RETENTION
    finally:await service.close()

async def test_failed_app_probe_keeps_actual_runtime_available(tmp_path,monkeypatch):
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    service.runtime=RuntimeManager()
    async def process(*args,**kwargs):return '98.0.0' if '-c' in args else ''
    monkeypatch.setattr(app_updates,'process',process)
    monkeypatch.setattr(app_updates.os,'kill',lambda *args:pytest.fail('Retained host must not terminate'))
    try:
        await app_updates.activate(manager)
        assert service.state['updates']['phase']=='error'
        assert not service.runtime._closed
    finally:await service.close()


@pytest.mark.parametrize('restriction', ['pending', 'unknown', 'foreign-host'])
async def test_runtime_replacement_preserves_execution_handoff_authority(tmp_path, restriction):
    service = AppService(tmp_path / 'app', RuntimeManager(), workspace=tmp_path)
    try:
        await service.dispatch('session.create', {})
        session = service._session()
        if restriction == 'foreign-host':
            session['executionHost'] = {'scope': 'local', 'id': 'different-host'}
            message = 'execution host differs'
        else:
            session['worktreeHandoffs'] = [{'phase': restriction}]
            message = 'handoff is pending or unconfirmed'
        boundary = copy.deepcopy({key: session.get(key) for key in
            ('worktreeHandoffs', 'executionHost', 'executionRevision', 'interruptionRevision')})
        with pytest.raises(ValueError, match=message):
            service.runtime._check_execution(session['id'])
        candidate = service.runtime_candidate()
        async with service.runtime_lifecycle():
            await service.replace_runtime(candidate)
        with pytest.raises(ValueError, match=message):
            candidate._check_execution(session['id'])
        assert {key: session.get(key) for key in boundary} == boundary
        assert not service.runtime.workers and not candidate.workers
        assert not candidate.pending_session_ids()
    finally:
        await service.close()
