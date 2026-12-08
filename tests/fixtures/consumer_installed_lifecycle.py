"""Installed package update and rollback in an owned offline Linux namespace.

Recovered from 4e895a2ba1a32351bbf5651d204bd6bd0885fdbc.
Uses real package/generation/worker probes and the canonical updater. Delivery
lookup is a selected local archive; the deliberate failure occurs after promotion.
No service, user account, model or production installation is changed.
"""
import argparse, asyncio, json, os, socket, subprocess, sys, time, uuid
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--archive', type=Path, required=True)
parser.add_argument('--archive-sha256', required=True)
parser.add_argument('--manifest-sha256', required=True)
parser.add_argument('--source', required=True)
parser.add_argument('--version', required=True)
parser.add_argument('--target', required=True)
parser.add_argument('--baseline-archive', type=Path, required=True)
parser.add_argument('--baseline-sha256', required=True)
parser.add_argument('--baseline-manifest-sha256', required=True)
parser.add_argument('--baseline-source', required=True)
parser.add_argument('--baseline-version', required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--phase', choices=('setup', 'lifecycle'), default='setup')
parser.add_argument('--linux-host-network-namespace', help='Original namespace observed by the owner before entering isolation')
parser.add_argument('--stage-service-update', action='store_true', help='After rollback, stage a distinct real update for the owned service owner')
parser.add_argument('--upgrade-closure-only', action='store_true', help='Keep rollback and managed-upgrade staging; omit separate direct-launch and observation timing checks')
args = parser.parse_args()
if args.upgrade_closure_only and not args.stage_service_update:
    parser.error('--upgrade-closure-only requires --stage-service-update')
ROOT = args.output.resolve()
ARCHIVE = args.archive.resolve()
SOURCE = args.source
VERSION = args.version
BASELINE_VERSION = args.baseline_version
DELIVERY = {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{VERSION}/amplifier-unified-{VERSION}-{args.target}.zip',
            'sha256': args.archive_sha256, 'manifestSha256': args.manifest_sha256, 'target': args.target}
BASELINE_DELIVERY = {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{BASELINE_VERSION}/amplifier-unified-{BASELINE_VERSION}-{args.target}.zip',
                     'sha256': args.baseline_sha256, 'manifestSha256': args.baseline_manifest_sha256, 'target': args.target}
BINDING = {'archive': str(ARCHIVE), 'source': SOURCE, 'version': VERSION,
           'delivery': DELIVERY, 'baseline': BASELINE_DELIVERY, 'baselineSource': args.baseline_source}
if sys.platform != 'linux':
    raise RuntimeError('Run in an owned fresh network namespace, never the host namespace')
sys.path.insert(0, str(Path(__file__).resolve().parent))
from consumer_linux_network import prove
prove(args.linux_host_network_namespace)
if args.phase == 'setup':
    ROOT.mkdir(parents=True, mode=0o700, exist_ok=False)
    (ROOT / 'fixture.json').write_text(json.dumps(BINDING))
else:
    if json.loads((ROOT / 'fixture.json').read_text()) != BINDING:
        raise RuntimeError('This fixture does not own the selected installation')

async def lifecycle():
    from amplifier_web import consumer_installation, consumer_updates, application_generations as generations, app_updates
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager, work_paused
    home=ROOT/'installed/app'
    owned=await app_updates.installed_target()
    assert owned[0] is None
    result={'targetDiscovery':'installer-owned, no uv','bootstrapPython':str(owned[2])}
    class QuietRuntime:
        async def close(self): pass
    service=AppService(home,QuietRuntime(),workspace=ROOT/'installed/workspace')
    service.port=18941
    manager=UpdateManager(service)
    service.update_manager=manager
    state=service.state['updates']
    state['application']={'status':'update','latest':'v'+VERSION,'revision':SOURCE,'consumerBundle':DELIVERY}
    state['applicationIntent']={'id':'private-offline-acceptance','scope':'app'}
    # The network-selected delivery is fixed private test input. No published
    # channel or OS restart is claimed; every package/probe/graph is real.
    async def local_archive(*args,**kwargs): return ARCHIVE
    consumer_updates.download=local_archive
    process=app_updates.process
    try:
        await app_updates.stage(manager)
        candidate=dict(state['pendingApp'])
        folder=generations.directory(home,SOURCE,candidate['generation'])
        validated=json.loads((folder/'validated.json').read_text())
        target={'folder':folder,'prefix':folder/'payload/python',**validated}
        candidate_python=generations.executable(target)
        result.update(stagedPackages=len(validated['componentGraph']),stageProbe=validated['probe'],generation=candidate['generation'])
        assert not generations.active(home)
        injected=[]
        async def failure_once(*args,**kwargs):
            if app_updates.PROBE in args and Path(args[0])==candidate_python:
                assert generations.active(home)['generation']==candidate['generation']
                assert work_paused(service.state)
                injected.append(True)
                raise RuntimeError('Deliberately injected candidate readiness failure')
            return await process(*args,**kwargs)
        app_updates.process=failure_once
        await app_updates.activate(manager)
        app_updates.process=process
        assert injected==[True]
        assert generations.active(home) is None
        assert not state.get('pendingReplacement') and not state.get('pendingRestart')
        assert not work_paused(service.state)
        assert state['phase']=='error' and 'restored' in state['detail'].lower()
        result['ordinaryUpdaterRollback']='verified original payload restored; work gate reopened'
        # Keep this independent result even if a later launch or update fails.
        (ROOT/'rollback-result.json').write_text(json.dumps({**result,
            'source':SOURCE,'archiveSha256':DELIVERY['sha256'],
            'manifestSha256':DELIVERY['manifestSha256'],
            'baselineVersion':BASELINE_VERSION,'candidateVersion':VERSION,
            'finalActiveGeneration':None},indent=2)+'\n')
        if args.upgrade_closure_only:
            # The actual managed update below still starts through the ordinary
            # stable launcher and must settle the authenticated successor.
            result.update(upgradeClosureOnly=True,
                stableLauncherAfterPromotion={'status':'not-run','reason':'upgrade-closure-only'},
                runtimeObservationSeconds={'status':'not-run','reason':'upgrade-closure-only'})
        else:
            # The full lifecycle also checks a separate direct promotion before
            # restoring the baseline for the later managed service update.
            promoted=generations.promote(home,validated,Path(owned[3]['installation']))
            generations.verify_candidate(promoted)
            launch=subprocess.run([owned[1],'--version'],capture_output=True,text=True,timeout=45,check=True)
            result['stableLauncherAfterPromotion']=launch.stdout.strip()
            assert launch.stdout.strip()=='amplifier-unified '+VERSION
            generations.restore(home,promoted,None,Path(owned[3]['installation']),expected_bootstrap=promoted['bootstrap'])
        result['finalActiveGeneration']=generations.active(home)
        assert result['finalActiveGeneration'] is None
        if not args.upgrade_closure_only:
            # Count/hash evidence for repeated serving observations.
            consumer_updates._observed_runtime.cache_clear()
            start=time.monotonic(); first=consumer_updates.running_runtime(home); cold=time.monotonic()-start
            start=time.monotonic(); second=consumer_updates.running_runtime(home); warm=time.monotonic()-start
            assert first is second
            result['runtimeObservationSeconds']={'cold':round(cold,4),'warm':round(warm,4)}
        (ROOT/'lifecycle-result.json').write_text(json.dumps(result,indent=2)+'\n')
        if args.stage_service_update:
            # Preserve the completed rollback above. This separately identified
            # second attempt leaves activation to the actual managed host.
            from consumer_wsl_service_update import seed_baseline_state
            from amplifier_web.shared_settings import atomic_write
            assert manager.running_identity['version']==BASELINE_VERSION
            assert manager.running_identity['revision']==args.baseline_source
            service.runtime=None  # Seed saved intent only; no conversation worker.
            with (ROOT/'service-update-intent.json').open('x') as stream:
                intent={'id':'wsl-service-update-'+uuid.uuid4().hex,'scope':'app'}
                json.dump(intent,stream)
            shared=ROOT/'installed/shared'
            if not (shared/'settings.yaml').exists():
                atomic_write(shared/'settings.yaml','providers: []\n',private=True)
            retained=await seed_baseline_state(service,ROOT/'installed')
            await manager.publish(application={'status':'update','latest':'v'+VERSION,
                'revision':SOURCE,'consumerBundle':DELIVERY},applicationIntent=intent)
            await app_updates.stage(manager)
            candidate=dict(state['pendingApp'])
            folder=generations.directory(home,SOURCE,candidate['generation'])
            validated=json.loads((folder/'validated.json').read_text())
            assert validated['probe']['ok'] and not generations.active(home)
            target={'folder':folder,'prefix':folder/'payload/python',**validated}
            staged={'source':SOURCE,'version':VERSION,'baselineSource':args.baseline_source,
                'baselineVersion':BASELINE_VERSION,'delivery':DELIVERY,'root':str(ROOT/'installed'),
                **retained,'intent':intent,
                'generation':candidate['generation'],'attemptId':candidate['attemptId'],
                'python':str(generations.executable(target)),'runningIdentity':manager.running_identity}
            atomic_write(ROOT/'service-update-stage.json',json.dumps(staged,indent=2)+'\n',private=True)
    finally:
        app_updates.process=process
        await service.close()
    return result

async def setup():
    from amplifier_web import consumer_installation as install
    try: socket.create_connection(('1.1.1.1',443),timeout=.3)
    except OSError as error: blocked=error.errno
    else: raise AssertionError('Network namespace is not isolated')
    assert blocked==101, blocked
    start=time.monotonic()
    first=await install.prepare(args.baseline_archive.resolve(),ROOT/'installed',delivery=BASELINE_DELIVERY,revision=args.baseline_source,version=BASELINE_VERSION,target=args.target,port=18941)
    second=await install.prepare(args.baseline_archive.resolve(),ROOT/'installed',delivery=BASELINE_DELIVERY,revision=args.baseline_source,version=BASELINE_VERSION,target=args.target,port=18941)
    assert first['status']=='installed' and second['status']=='current'
    assert first['network']==second['network']
    launcher=subprocess.run([first['launcher'],'--version'],capture_output=True,text=True,timeout=45,check=True)
    assert launcher.stdout.strip()=='amplifier-unified '+BASELINE_VERSION
    runtime=install.baseline_runtime(ROOT/'installed/app')
    env={**os.environ,**runtime.environment(),'AMPLIFIER_WEB_HOME':str(ROOT/'installed/app'),
         'AMPLIFIER_HOME':str(ROOT/'installed/shared'),'AMPLIFIER_SESSION_STATE_HOME':str(ROOT/'installed/ownership')}
    result=subprocess.run([str(runtime.python),'-B','-I',__file__,*sys.argv[1:],'--phase','lifecycle'],env=env,capture_output=True,text=True,timeout=240)
    if result.returncode:
        print(result.stdout,flush=True);print(result.stderr,file=sys.stderr,flush=True)
        raise RuntimeError('Installed lifecycle check failed')
    observed=json.loads((ROOT/'lifecycle-result.json').read_text())
    report={'source':SOURCE,'archiveSha256':DELIVERY['sha256'],'manifestSha256':DELIVERY['manifestSha256'],
            'artifact':'private draft candidate; no publication asserted','externalNetworking':'blocked (ENETUNREACH)',
            'baselineVersion':BASELINE_VERSION,'candidateVersion':VERSION,'firstInstall':first['status'],'repeatInstall':second['status'],'tlsSetup':first['network'],
            'stableLauncher':launcher.stdout.strip(),**observed,'elapsedSeconds':round(time.monotonic()-start,3),
            'limits':['Local exact candidate delivery; no public release channel selection or OS restart claimed.',
                      'No OS startup registration, native UI, browser trust, real listener readiness, or service restart tested.',
                      'No user account, chat, credential, or production state copied.']}
    (ROOT/'result.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))

asyncio.run(lifecycle() if args.phase == 'lifecycle' else setup())
