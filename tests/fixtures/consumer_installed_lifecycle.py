"""Installed package update and rollback under an owned offline POSIX boundary.

Uses real package/generation/worker probes and the canonical updater. Delivery
lookup is a selected local archive; the deliberate failure occurs after promotion.
No service, user account, model or production installation is changed.
"""
import argparse, asyncio, errno, json, os, socket, subprocess, sys, time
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
args = parser.parse_args()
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
if tuple(map(int, BASELINE_VERSION.split('.'))) >= tuple(map(int, VERSION.split('.'))):
    raise RuntimeError('Select two distinct releases, with an earlier baseline')
if sys.platform == 'linux':
    if os.readlink('/proc/self/ns/net') == os.readlink('/proc/1/ns/net'):
        raise RuntimeError('Run in an owned fresh network namespace, never the host namespace')
    if [name for _, name in socket.if_nameindex()] != ['lo']:
        raise RuntimeError('The qualification namespace must contain only loopback')
    ISOLATION = 'Linux network namespace containing only loopback'
elif sys.platform == 'darwin':
    # Recheck in both the current controller and the installed baseline process.
    # The policy propagates to candidate probes and the stable launcher too.
    for family, address in ((socket.AF_INET, '1.1.1.1'),
                            (socket.AF_INET6, '2606:4700:4700::1111')):
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(family, kind) as probe:
                probe.settimeout(1)
                try:
                    if kind == socket.SOCK_STREAM: probe.connect((address, 443))
                    else: probe.sendto(b'consumer-isolation-probe', (address, 443))
                except OSError as error:
                    if error.errno != errno.EPERM:
                        raise RuntimeError('macOS did not positively deny external IP traffic') from error
                else:
                    raise RuntimeError('Run under the consumer loopback-only macOS policy')
    ISOLATION = 'macOS policy denies external IPv4/IPv6 TCP/UDP in every child'
else:
    raise RuntimeError('No qualified offline boundary for this platform')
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
        # The same unmodified qualified generation can be selected by the
        # existing launch-target owner and reached through the stable launcher.
        promoted=generations.promote(home,validated,Path(owned[3]['installation']))
        generations.verify_candidate(promoted)
        launch=subprocess.run([owned[1],'--version'],capture_output=True,text=True,timeout=45,check=True)
        result['stableLauncherAfterPromotion']=launch.stdout.strip()
        assert launch.stdout.strip()=='amplifier-unified '+VERSION
        generations.restore(home,promoted,None,Path(owned[3]['installation']),expected_bootstrap=promoted['bootstrap'])
        result['finalActiveGeneration']=generations.active(home)
        # Count/hash evidence for repeated serving observations.
        consumer_updates._observed_runtime.cache_clear()
        start=time.monotonic(); first=consumer_updates.running_runtime(home); cold=time.monotonic()-start
        start=time.monotonic(); second=consumer_updates.running_runtime(home); warm=time.monotonic()-start
        assert first is second
        result['runtimeObservationSeconds']={'cold':round(cold,4),'warm':round(warm,4)}
        (ROOT/'lifecycle-result.json').write_text(json.dumps(result,indent=2)+'\n')
    finally:
        app_updates.process=process
        await service.close()
    return result

async def setup():
    from amplifier_web import consumer_installation as install
    try: socket.create_connection(('1.1.1.1',443),timeout=.3)
    except OSError as error: blocked=error.errno
    else: raise AssertionError('Network namespace is not isolated')
    assert blocked == (errno.EPERM if sys.platform == 'darwin' else errno.ENETUNREACH), blocked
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
            'artifact':'private draft candidate; no publication asserted','externalNetworking':ISOLATION,
            'baselineVersion':BASELINE_VERSION,'candidateVersion':VERSION,'firstInstall':first['status'],'repeatInstall':second['status'],'tlsSetup':first['network'],
            'stableLauncher':launcher.stdout.strip(),**observed,'elapsedSeconds':round(time.monotonic()-start,3),
            'limits':['Local exact candidate delivery; no public release channel selection or OS restart claimed.',
                      'No OS startup registration, native UI, browser trust, real listener readiness, or service restart tested.',
                      'No user account, chat, credential, or production state copied.']}
    (ROOT/'result.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))

asyncio.run(lifecycle() if args.phase == 'lifecycle' else setup())
