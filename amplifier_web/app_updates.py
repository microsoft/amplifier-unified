"""Public GitHub release channel; candidate tool installation is isolated."""
import asyncio
import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import uuid
from importlib import metadata
from . import __version__
from .app_optional_features import OPTIONAL_EXTRAS, installed_extras
from .host.config import write_private
from .updates import process
from . import app_component_graph as components
from . import app_release_artifacts as artifacts

REPOSITORY='microsoft/amplifier-unified'
SOURCE='https://github.com/'+REPOSITORY
RETIRED_EXTRAS=frozenset({'native-desktop', 'managed-browser'})

PROBE = r'''import json,os,sys
facts={"ok":False,"stage":"imports","isolated":bool(sys.flags.isolated),"pythonVersion":"%s.%s.%s"%sys.version_info[:3]}
try:
 from pathlib import Path
 extras=sys.argv[1:]
 # An older updater may record these retired extras in a validated generation.
 # Accept their historical names, without claiming either capability here.
 assert len(extras)==len(set(extras)) and all(extra in {"native-desktop","managed-browser","tui","decisions-openai","decisions-azure","decisions-jev","decisions-local"} for extra in extras)
 import amplifier_web
 from amplifier_web import __version__
 from amplifier_web.server import create_app
 facts["version"]=__version__
 facts["stage"]="package"
 p=Path(amplifier_web.__file__).resolve().parent
 facts["packageInEnvironment"]=p.is_relative_to(Path(sys.prefix).resolve())
 assert facts["packageInEnvironment"]
 facts["stage"]="assets"
 facts["frontendPresent"]=(p/"static/index.html").is_file()
 assert facts["frontendPresent"]
 facts["stage"]="login"
 if sys.platform=="win32":
  from amplifier_web.browser_entry import current_owner_sid
  facts["loginAvailable"]=bool(current_owner_sid())
 else:
  import pam
  facts["loginAvailable"]=callable(pam.authenticate)
 assert facts["loginAvailable"]
 if "tui" in extras:
  import os
  from amplifier_tui.connected import main
  from amplifier_tui.launcher import executable
  facts["stage"]="terminal"
  binary=executable(None)
  assert callable(main) and binary.is_relative_to(Path(sys.prefix).resolve())
  assert binary.is_file() and os.access(binary,os.X_OK)
 for extra,module in {"decisions-openai":"amplifier_module_provider_openai.decisions", "decisions-azure":"amplifier_module_provider_azure_openai.decisions", "decisions-jev":"amplifier_module_provider_jev.catalog", "decisions-local":"amplifier_module_provider_local_decisions.catalog"}.items():
  if extra in extras:
   import importlib
   catalog=importlib.import_module(module).catalog()
   assert catalog["schema_version"]==2 and callable(catalog["validate"])
 facts["stage"]="worker-imports"
 import subprocess,tempfile
 worker_probe = """
import importlib.metadata,importlib.util,sys
from pathlib import Path
from types import SimpleNamespace
package=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location("candidate_bootstrap",package/"runtime_bootstrap.py")
bootstrap=importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
paths=list(sys.path)
web=bootstrap.bootstrap_app_package()
assert bootstrap.bootstrap_app_package() is web
from amplifier_web.collaboration_input import checkpoint_anchors,admit,steer
from amplifier_operations.coordination import fingerprint
import amplifier_operations
assert checkpoint_anchors([],SimpleNamespace(generation=None))==[]
assert callable(admit) and callable(steer) and callable(fingerprint)
assert Path(web.__file__).resolve()==package/"__init__.py"
assert Path(amplifier_operations.__file__).resolve()==package.parent/"amplifier_operations/__init__.py"
assert sys.path==paths and str(package.parent) not in sys.path
assert importlib.util.find_spec("pam") is None
try:
 importlib.metadata.distribution("amplifier-unified")
except importlib.metadata.PackageNotFoundError:
 pass
else:
 raise AssertionError("Host distribution metadata is visible to the worker")
"""
 # A host import can pass while a separately prepared worker cannot load the
 # app's own sibling packages. Use this installed candidate, outside its root,
 # without host site-packages, environment paths, or user-site metadata.
 with tempfile.TemporaryDirectory() as cwd:
  result=subprocess.run([sys.executable,"-B","-I","-S","-c",worker_probe,str(p)],
                        cwd=cwd,capture_output=True,text=True,timeout=15,
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
 assert result.returncode==0
 facts["workerImportsAvailable"]=True
 facts.update(ok=True,stage="complete")
except Exception as error:
 name=type(error).__name__
 facts["errorType"]=name if name in {"AssertionError","ImportError","ModuleNotFoundError","FileNotFoundError","PermissionError","OSError","RuntimeError","ValueError"} else "Exception"
print("AMPLIFIER_UPDATE_PROBE="+json.dumps(facts),flush=True)
if not facts["ok"]:raise SystemExit(1)
'''


def verified_version(manager,output,expected,phase):
    from .update_diagnostics import probe_record
    report=probe_record(output)
    version=report.get('version') if report and report.get('ok') else output.strip() if report is None else None
    if version_tuple(version)!=version_tuple(expected) or version_tuple(version) is None:
        facts={'errorType':'ValueError'}
        if version_tuple(expected):facts['expectedVersion']=expected.removeprefix('v')
        if version_tuple(version):facts['observedVersion']=version.removeprefix('v')
        if report:facts['probe']=report
        manager.diagnostics.record(phase,'failed',**facts)
        raise ValueError('The probed package does not match the validated release version')
    return version.removeprefix('v')

def version_tuple(value):
    match=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)',value or '')
    return tuple(map(int,match.groups())) if match else None


def supersedes_staged(release, pending):
    """Only a newer published app may supersede an unactivated app candidate."""
    latest = version_tuple(release.get('latest'))
    staged = version_tuple(pending.get('latest') or pending.get('version'))
    if release.get('releaseRecipe') is not None:
        return bool(not pending.get('featureSelection') and release.get('status') == 'update'
                    and release.get('canInstall') is not False and latest and staged and latest >= staged
                    and type(release.get('releaseSequence')) is int
                    and release['releaseSequence'] > pending.get('releaseSequence', 0)
                    and re.fullmatch('[a-f0-9]{40}', str(release.get('revision', ''))))
    return bool(not pending.get('featureSelection') and release.get('status') == 'update'
                and release.get('canInstall') is not False and latest and staged and latest > staged
                and re.fullmatch('[a-f0-9]{40}', str(release.get('revision', '')))
                and release['revision'] != pending.get('revision'))


async def check_staged(manager):
    """Refresh availability under the update lock without changing its receipt.

    Check remains read-only. The existing install intent stages any newer target
    separately, and only a successful probe replaces pendingApp. A failed lookup
    leaves the previously qualified target usable, including while offline.
    """
    state = manager.service.state['updates']
    pending_app = state.get('pendingApp')
    pending = pending_app or manager.running_identity
    await manager.publish(applicationCheckPending=True, lastAttempt=time.time())
    try:
        from .release_channel_settings import selected as selected_channel
        release = await check(channel=selected_channel(manager.service))
        previous = state.get('application', {})
        if release.get('status') == 'check_failed':
            await manager.publish(applicationCheckWarning=(
                'Could not check for a newer release. The prepared update is still available.'
                if pending_app else 'Could not check for a newer application release. The staged Smart Tool is kept.'))
            return
        # A stale mirror/older channel result must not discard a newer known
        # target, downgrade a candidate, or relabel a moved tag as validated.
        known = previous if supersedes_staged(previous, pending) else pending
        matches = (release.get('revision') == known.get('revision')
                   and version_tuple(release.get('latest')) == version_tuple(known.get('latest')))
        if supersedes_staged(release, known) or (
                matches and (pending_app or supersedes_staged(release, manager.running_identity))):
            release['runningRevision'] = manager.running_identity['revision']
            items = [release if row.get('id') == 'application' else row for row in state.get('items', [])]
            if not any(row.get('id') == 'application' for row in items):
                items.append(release)
            counts = {} if pending_app else {
                'available': max(1, state.get('available', 0) + int(not state.get('appAvailable')))}
            await manager.publish(application=release, items=items, appAvailable=True, **counts)
        await manager.publish(lastCheck=time.time(), applicationCheckWarning=None)
    finally:
        await manager.publish(applicationCheckPending=False, pendingAppCheckAt=time.time())

def git_environment():
    from .reset import repository_environment
    return repository_environment()






def validated_extras(extras, *, allow_retired=False):
    allowed = set(OPTIONAL_EXTRAS) | (RETIRED_EXTRAS if allow_retired else set())
    if (not isinstance(extras,list) or
        any(not isinstance(extra,str) or extra not in allowed for extra in extras) or
        len(extras)!=len(set(extras))):
        raise ValueError('Unsupported optional application features')
    return sorted(extras)

def supported_extras(recorded):
    """Compare an old qualification without rewriting its original receipt."""
    return [extra for extra in validated_extras(recorded, allow_retired=True)
            if extra not in RETIRED_EXTRAS]

def install_requirement(revision,extras,artifact=None):
    extras=validated_extras(extras)
    if artifact is not None:
        return artifacts.requirement(artifact, extras)
    source='git+'+SOURCE+'@'+revision
    return 'amplifier-unified['+','.join(extras)+'] @ '+source if extras else source

def application_state():
    from .release_notes import history
    try:
        editable=bool(json.loads(metadata.distribution('amplifier-unified').read_text('direct_url.json') or '{}').get('dir_info',{}).get('editable'))
    except (metadata.PackageNotFoundError,ValueError,TypeError):
        editable=False
    return {'id':'application','label':'Amplifier Unified','kind':'app','current':__version__,'repository':SOURCE,
            'channel':'recommended','canInstall':not editable,'status':'not_checked','detail':'Check your selected update channel.',
            'releaseNotes':history()}

async def github_read(path, *, raw=False, timeout=30):
    """Read public metadata first, even when a signed-in account is restricted."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get('https://api.github.com/' + path,
                headers={'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
                         'User-Agent': 'amplifier-unified-updates'})
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                raise ValueError('Release metadata is too large')
            return response.text
    except httpx.HTTPError as exc:
        # A latest-release redirect has no asset inventory. It cannot prove
        # that the bridge advertises no newer application or platform release.
        if os.environ.get('AMPLIFIER_GITHUB_ACCESS') != 'anonymous' and shutil.which('gh'):
            try:
                return await process('gh', 'api', *(['-H', 'Accept: application/vnd.github.raw+json'] if raw else []), path, timeout=timeout)
            except (RuntimeError, TimeoutError, OSError):
                pass
        raise RuntimeError('The release channel could not be reached') from exc


RELEASE_CHECK_STAGES = frozenset({'release_metadata', 'release_revision', 'components'})
RELEASE_CHECK_REASONS = frozenset({'timeout', 'git_missing', 'invalid_response', 'unavailable', 'certificate', 'roots_unavailable'})
_RELEASE_CHECK_DETAILS = {
    'release_metadata': 'Could not read published-release metadata. Check this host’s network access to GitHub, then check for updates again.',
    'release_revision': 'Published-release metadata was read, but its Git tag could not be verified. Check Git and this host’s access to the public repository, then check for updates again.',
    'components': 'The published application release was verified, but its component check failed. Review source details, then check for updates again.',
}


async def check(*, channel=None):
    """Resolve a single public channel recipe, without GitHub API or Git."""
    from . import release_channels
    from .consumer_updates import current_delivery
    chosen = release_channels.channel(channel or release_channels.DEFAULT)
    base = {**application_state(), 'channel': chosen}
    try:
        selected = await asyncio.to_thread(release_channels.resolve, chosen)
        recipe = selected['recipe']
        installed = current_delivery()
        current_recipe = installed.get('recipe') if installed else None
        comparison = release_channels.compare(recipe, version=__version__, installed_recipe=current_recipe)
        available = comparison == 'update'
        launcher_ready = not available or not base['canInstall'] or await _composed_bootstrap_ready()
        if version_tuple(recipe['version']) > version_tuple(__version__):
            from .release_notes import MAX_BYTES, parse, history
            try:
                url = ('https://raw.githubusercontent.com/' + REPOSITORY + '/' + recipe['revision']
                       + '/amplifier_web/release-notes.json')
                raw = await asyncio.to_thread(release_channels.read_public, url, limit=MAX_BYTES)
                base['releaseNotes'] = history(parse(raw.decode(), recipe['version']), 'v' + recipe['version'])
            except (ValueError, RuntimeError, OSError, TimeoutError):
                base['releaseNotesWarning'] = 'Release notes could not be loaded. Installed history is still available.'
        return {**base, 'status': 'update' if available else 'current',
                'canInstall': base['canInstall'] and launcher_ready,
                'waitingForSettlement': not launcher_ready,
                'latest': 'v' + recipe['version'], 'revision': recipe['revision'],
                'consumerBundle': release_channels.delivery(selected),
                'releaseRecipe': selected['artifact'], 'releaseSequence': recipe['sequence'],
                'componentUpdates': [], 'publishedAt': None,
                'url': SOURCE + '/releases/tag/v' + recipe['version'],
                'releaseBehind': comparison == 'ahead',
                'detail': (COMPOSED_BOOTSTRAP_WAIT if not launcher_ready else
                           'This installation is newer than this channel. Updates will resume when it catches up.'
                           if comparison == 'ahead' else
                           'An update is available. Amplifier will keep your chats and settings.' if available else
                           'Amplifier is up to date for this channel.')}
    except (ValueError, KeyError, RuntimeError, TimeoutError, OSError) as error:
        return {**base, 'status': 'check_failed', 'checkStage': 'release_metadata',
                'checkReason': ('invalid_response' if isinstance(error, (ValueError, KeyError)) else
                                'timeout' if isinstance(error, TimeoutError) else 'unavailable'),
                'detail': 'Could not check this update channel. Check the connection and try again. No update was installed.'}

def _require_channel(manager, release):
    from .release_channel_settings import selected
    # A prepared historical receipt keeps its original protocol. New recipe
    # candidates bind the captured preference across every qualification await.
    if release.get('releaseRecipe') is not None and release.get('channel') != selected(manager.service):
        raise ValueError('The update channel changed. Check for updates again.')


COMPOSED_BOOTSTRAP_WAIT = (
    'Amplifier needs to finish updating its launcher first. '
    'If this message remains after restarting, run the installer again. Your chats will be kept.')


async def _composed_bootstrap_ready(home=None):
    """The current reader must be installed where the stable launcher starts.

    A new app reached through an old launch pointer cannot teach that launcher
    the composed receipt format. Normal settlement or external setup does that;
    neither a public channel listing nor the running app version proves it.
    """
    from .application_generations import active
    from .host.config import app_home
    home = app_home() if home is None else home
    if active(home) is not None:
        return False
    from .consumer_updates import running_runtime
    if running_runtime(home) is not None:
        # Serving provenance already verifies the payload using the canonical
        # signature cache. Read its private stable binding, rather than hash a
        # complete native runtime again for each availability check.
        from .consumer_installation import record
        stable_prefix = record(home)['bootstrap']
    else:
        _, _, _, installed = await installed_target()
        stable_prefix = installed['installation']
    prefix = Path(sys.prefix).resolve()
    return (prefix == Path(stable_prefix).resolve()
            and Path(__file__).resolve().is_relative_to(prefix)
            and active(home) is None)


async def _require_composed_bootstrap(release, home):
    if ((release.get('consumerBundle') or {}).get('kind') == 'composed'
            and not await _composed_bootstrap_ready(home)):
        raise ValueError(COMPOSED_BOOTSTRAP_WAIT)


async def stage(manager, *, feature=None, request_id=None):
    from .app_features import selection
    selected = selection(manager, feature, request_id) if feature else None
    revision = selected['hostApp']['revision'] if selected else manager.service.state['updates'].get('application',{}).get('revision')
    extras = validated_extras(selected['extras'] if selected else installed_extras())
    manager.diagnostics.begin('application',revision,application_extras=extras)
    manager.diagnostics.record('stage','started')
    try:await _stage(manager, selected=selected, extras=extras)
    except asyncio.CancelledError:raise
    except Exception:
        phase=manager.diagnostics.state.get('latest',{}).get('phase','stage')
        if manager.diagnostics.state.get('latest',{}).get('status')!='failed':manager.diagnostics.record(phase,'failed',errorType='ValueError')
        from .update_command_details import guidance
        await manager.publish(phase='error',error='Application update failed during '+phase.replace('-',' ')+'. The running host was retained.'+
                              guidance(manager.diagnostics.state.get('lastFailure', {})))
        raise


async def _stage(manager, *, selected=None, extras):
    release=({'status':'update','revision':selected['hostApp']['revision'],
              'latest':selected['hostApp']['version'],'featureSelection':selected}
             if selected else manager.service.state['updates'].get('application',{}))
    if release.get('canInstall') is False:
        if release.get('waitingForSettlement'):
            raise ValueError(COMPOSED_BOOTSTRAP_WAIT)
        raise ValueError('This development preview is managed by its owner. Update its checkout and restart it to install a new app version.')
    if release.get('status')!='update':raise ValueError('Check for an application release first')
    _require_channel(manager, release)
    revision=release['revision']
    if not re.fullmatch('[0-9a-f]{40}',revision):raise ValueError('Invalid release revision')
    from .consumer_updates import running_runtime
    packaged = running_runtime(manager.home)
    if packaged is not None or release.get('consumerBundle') is not None:
        if selected:
            raise ValueError('Packaged optional capability updates require a complete selected payload.')
        return await _stage_consumer(manager, release, extras)
    generation=uuid.uuid4().hex
    from .application_generations import directory
    folder=directory(manager.home, revision, generation)
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    env={**git_environment(),'UV_TOOL_DIR':str(folder/'tools'),'UV_TOOL_BIN_DIR':str(folder/'bin')}
    uv=shutil.which('uv')
    if not uv:raise ValueError('Install uv before updating the application')
    host_graph=manager.diagnostics.sync('host-components',components.installed_graph)
    resolution_args=['--upgrade','--refresh']
    if selected:
        # This explicit addition must not opportunistically upgrade or omit a
        # pre-existing distribution, including packages beyond app dependencies.
        from .app_features import validate_selection
        from .app_feature_probe import installed_dependency_extras
        validate_selection(manager, selected, extras)
        await manager.diagnostics.run('target-discovery',installed_target)
        dependency_extras=manager.diagnostics.sync('host-dependency-extras',installed_dependency_extras,extras)
        manager.diagnostics.sync('host-components-record',write_private,folder/'host-components.txt',components.requirements(host_graph,extras=dependency_extras))
        resolution_args=['--refresh','--overrides',str(folder/'host-components.txt'),
                         '--with-requirements',str(folder/'host-components.txt')]
    await manager.publish(phase='staging',detail='Installing the app release in an isolated environment…',error=None)
    # Ordinary updates consume published bytes. Same-app additions preserve an
    # existing Git source or the exact qualified wheel, never a newer release.
    artifact = None
    if not selected or selected['hostApp'].get('delivery'):
        artifact = await manager.diagnostics.run('candidate-artifact', artifacts.prepare,
            folder, release['latest'], revision,
            delivery=selected['hostApp']['delivery'] if selected else None)
    await manager.diagnostics.run('candidate-install',process,uv,'tool','install','--force',*resolution_args,install_requirement(revision,extras,artifact),env=env,timeout=900)
    python=folder/'tools/amplifier-unified'/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    output=await manager.diagnostics.run('candidate-probe',process,python,'-I','-c',PROBE,*extras,timeout=30)
    installed=verified_version(manager,output,release['latest'],'candidate-version')
    graph=await manager.diagnostics.run('candidate-components',components.read_graph,process,python,
        **({'artifact': artifact} if artifact is not None else {}))
    app=next((item for item in graph if item['name']=='amplifier-unified'),{})
    if app.get('revision')!=revision or app.get('url')!=SOURCE or app.get('version')!=installed:
        raise ValueError('Candidate component graph does not match the selected application')
    if artifact is not None and app.get('delivery') != {key: artifact[key] for key in ('url', 'sha256')}:
        raise ValueError('Candidate component graph does not match the verified release artifact')
    if selected:
        from .app_features import require_preserved_components
        require_preserved_components(graph, host_graph)
        from .app_feature_probe import DEPENDENCY_PROBE
        await manager.diagnostics.run('candidate-dependencies',process,python,'-I','-c',DEPENDENCY_PROBE,*extras,timeout=30)
    from . import app_worker_qualification
    worker_selection = app_worker_qualification.prepared(manager.home)
    worker_readiness = None
    if worker_selection and worker_selection['readiness'] == 'prepared':
        worker_readiness = await manager.diagnostics.run('candidate-worker-start', app_worker_qualification.qualify,
            manager.home, python, folder, worker_selection)
    manager.diagnostics.sync('candidate-components-record',write_private,folder/'components.txt',components.requirements(graph))
    artifact_proof = {}
    if artifact is not None:
        from .application_generations import bootstrap_identity
        artifact_proof = {'artifact': artifact, 'installation': bootstrap_identity(python.parent.parent)}
    manager.diagnostics.sync('candidate-record',write_private,folder/'validated.json',json.dumps({'revision':revision,'version':installed,'hostVersion':__version__,'attemptId':manager.diagnostics.state['attemptId'],'extras':extras,'generation':generation,'componentGraph':graph,'componentDigest':components.digest(graph),'hostGraph':host_graph,'hostDigest':components.digest(host_graph),'retainedWorker':worker_selection,'retainedWorkerResult':worker_readiness,**artifact_proof,**({'featureSelection':selected} if selected else {})}))
    manager.diagnostics.clear_failure()
    manager.diagnostics.record('stage','succeeded',observedVersion=installed)
    intent = manager.service.state['updates'].get('applicationIntent')
    await _publish_staged(manager, {**release,'attemptId':manager.diagnostics.state['attemptId'],'generation':generation,'extras':extras,
        **({'updateIntent': copy.deepcopy(intent)} if intent is not None else {})})
    if selected:
        from .app_features import record
        await record(manager, selected['requestId'], 'qualified', selection=selected,
                     generation=generation, componentDigest=components.digest(graph),
                     detail='Same app and existing components preserved. Waiting for idle guarded activation.')

async def _stage_consumer(manager, release, extras):
    from . import consumer_updates
    from .application_generations import directory
    selection = release.get('consumerBundle')
    if not isinstance(selection, dict):
        raise ValueError('The selected release has no complete payload for this installation.')
    version = artifacts.stable_version(release['latest'])
    selection = consumer_updates.validate_delivery(selection, version=version, target=selection.get('target'))
    await _require_composed_bootstrap(release, manager.home)
    generation = uuid.uuid4().hex
    folder = directory(manager.home, release['revision'], generation)
    # Download belongs to the attempt, outside the not-yet-created generation.
    download_folder = manager.directory / 'consumer-downloads' / generation
    host_graph = manager.diagnostics.sync('host-components', components.installed_graph)
    await manager.publish(phase='staging', detail='Preparing the complete app update…', error=None)
    archive = await manager.diagnostics.run('candidate-artifact', consumer_updates.download,
        download_folder, selection, version=version, target=selection['target'])
    candidate = await manager.diagnostics.run('candidate-probe', consumer_updates.stage_candidate,
        manager.home, archive, delivery=selection, revision=release['revision'], version=version,
        target=selection['target'], generation=generation)
    if candidate['extras'] != extras:
        raise ValueError('This complete payload does not preserve the installed optional capabilities; the current app is kept.')
    from . import app_worker_qualification
    worker = app_worker_qualification.prepared(manager.home)
    readiness = None
    if worker and worker['readiness'] == 'prepared':
        from .application_generations import executable
        readiness = await manager.diagnostics.run('candidate-worker-start', app_worker_qualification.qualify,
            manager.home, executable(candidate), folder, worker)
    record = {key: value for key, value in candidate.items() if key not in {'folder', 'prefix'}}
    record.update(hostVersion=__version__, attemptId=manager.diagnostics.state['attemptId'],
                  hostGraph=host_graph, hostDigest=components.digest(host_graph),
                  retainedWorker=worker, retainedWorkerResult=readiness)
    manager.diagnostics.sync('candidate-record', write_private, folder/'validated.json', json.dumps(record))
    _require_channel(manager, release)
    await _require_composed_bootstrap(release, manager.home)
    manager.diagnostics.clear_failure()
    manager.diagnostics.record('stage', 'succeeded', observedVersion=version)
    intent = manager.service.state['updates'].get('applicationIntent')
    await _publish_staged(manager, {**release, 'attemptId': record['attemptId'],
        'generation': generation, 'extras': extras,
        **({'updateIntent': copy.deepcopy(intent)} if intent is not None else {})})


async def _publish_staged(manager, release):
    # Historical unknown outcomes are not evidence of running work. Observe
    # their current owners before the first prepared-state publication; final
    # activation still rechecks and retains native ownership through replacement.
    operations = getattr(manager.service, 'operations', None)
    if operations is not None:
        async with manager.service.lock:
            operations.reconcile_app_dependencies()
    from .update_health import PREPARED_WAITING
    await manager.publish(phase='app-staged', pendingApp=release, detail=PREPARED_WAITING)


async def activate(manager, *, force=None):
    async with manager.service.runtime_lifecycle():
        await _activate_serialized(manager, force=force)


async def _activate_serialized(manager, *, force=None):
    if force is not None:
        from .update_restart import require, RestartRejected
        require(manager, force)
        if manager.lock.locked():
            raise RestartRejected('An update operation is already running. Review it before confirming again.')
    if manager.lock.locked() or manager.closed:return
    revoked = None
    try:
        async with manager.lock:
            state = manager.service.state['updates']
            pending = state.get('pendingApp') or {}
            from .safe_update import waiting
            pinned = waiting(state)
            if force is None and not pinned and supersedes_staged(state.get('application', {}), pending):
                # A check may finish while activation waits for the runtime owner.
                # Let the existing install intent qualify that newer target first.
                # Explicit force confirmation remains bound to its exact candidate.
                manager.wakeup.set()
                return
            selected = pending.get('featureSelection')
            try:
                with ExitStack() as holds:
                    try:
                        await _activate(manager, force=force, holds=holds)
                    finally:
                        # Before the handlers below wait for anything.
                        revoked = _end_replacement(manager)
            except Exception as error:
                from .update_restart import RestartRejected
                if isinstance(error, RestartRejected):
                    raise
                if isinstance(selected,dict) and isinstance(selected.get('requestId'),str):
                    from .app_features import record
                    await record(manager, selected['requestId'], 'error', detail='Feature activation failed validation. No installation was replayed; inspect the update diagnostics.')
                from .update_diagnostics import exception_facts
                last=manager.diagnostics.state.get('latest',{})
                if last.get('status')!='failed':
                    manager.diagnostics.begin('application',pending.get('revision'),application_extras=pending.get('extras'))
                    manager.diagnostics.record('activation-validation','failed',**exception_facts(error))
                state=manager.service.state['updates']
                if isinstance(state.get('pendingApp'),dict) and state['pendingApp'].get('generation') and state.get('phase')!='activating':
                    # Preserve the failed generation as evidence, but allow a later
                    # explicit Install to create a new candidate. Never retry effects.
                    await manager.publish(phase='error',pendingApp=None,appAvailable=state.get('application',{}).get('status')=='update' if selected else True,
                        error='The staged application changed or could not be validated. Install again to prepare a new candidate.',
                        detail='The running host and previous candidate evidence were preserved.')
                raise
    finally:
        try:
            async with manager.service.lock:
                # The update lock itself suppresses these actions. Derive from
                # current owners after releasing it, including a busy return.
                if manager._derive_state() or revoked:
                    manager.service._publish_changes(globals={'updates'})
        except Exception:
            # Preserve the activation outcome if publication fails. Any live
            # replacement claim was already withdrawn before an earlier await.
            pass


def _end_replacement(manager):
    """This process no longer executes a replacement. Synchronous: it waits for nothing.

    None: no replacement began. Otherwise whether the published claim changed.
    A cancellation, a failed state write or a failed derivation after this
    cannot leave an unconfirmed marker shown as a running update.
    """
    attempt, manager._replacing = getattr(manager, '_replacing', None), None
    if attempt is None:
        return None
    from .update_health import release_replacement, publish as publish_health
    release_replacement(attempt)
    state = manager.service.state['updates']
    if state.get('activation') != 'installing':
        return False
    state['activation'] = None
    try:
        publish_health(manager)
    except Exception:
        pass
    return True


async def installed_target():
    """Resolve the verified bootstrap and launcher that own this running host."""
    from .consumer_updates import running_runtime
    from .host.config import app_home
    packaged = await asyncio.to_thread(running_runtime, app_home())
    if packaged is not None:
        from .consumer_installation import installed_target as consumer_target
        owned = await asyncio.to_thread(consumer_target, app_home())
        if Path(owned['python']) != packaged.python:
            raise ValueError('The serving payload differs from the installer launch target')
        return None, str(owned['launcher']), Path(owned['python']), {
            'version': __version__, 'installation': str(owned['bootstrap']), 'source': None}
    uv=shutil.which('uv')
    background = None
    if os.name == 'nt':
        from .windows_service import installed_target as background_target
        from .host.config import app_home
        background = await asyncio.to_thread(background_target, app_home())
    if background is not None:
        if not uv:
            raise ValueError('The private background installation is missing its uv helper.')
        prefix, launcher = background
        return uv, str(launcher), Path(sys.prefix) / 'Scripts/python.exe', {
            'version': __version__, 'installation': str(prefix), 'source': None}
    # Avoid PATHEXT manufacturing ".EXE" in an otherwise canonical pathname.
    # The native owner deliberately compares exact component spellings.
    executable=shutil.which('amplifier-unified.exe' if os.name=='nt' else 'amplifier-unified')
    if not uv or not executable:
        raise ValueError('Install and launch this app with uv tool before applying application updates')
    env=git_environment()
    tool_root=Path(await process(uv,'tool','dir',env=env,timeout=10)).expanduser()
    bin_root=Path(await process(uv,'tool','dir','--bin',env=env,timeout=10)).expanduser()
    # Retain lexical Windows components for the native reparse/ACL boundary.
    if os.name!='nt':
        tool_root,bin_root=tool_root.resolve(),bin_root.resolve()
    prefix=tool_root/'amplifier-unified'
    launcher=prefix/('Scripts/amplifier-unified.exe' if os.name=='nt' else 'bin/amplifier-unified')
    public_launcher=bin_root/('amplifier-unified.exe' if os.name=='nt' else 'amplifier-unified')
    from .application_generations import active, supports
    from .host.config import app_home
    generation = active(app_home())
    owns_prefix = Path(sys.prefix).resolve() == prefix.resolve()
    if generation and supports(prefix):
        owns_prefix = owns_prefix or Path(sys.prefix).resolve() == generation['prefix'].resolve()
    if not owns_prefix:
        raise ValueError('This host is not running from the active uv tool installation. Restart it using that installation before updating; no global tool was changed.')
    if os.name=='nt':
        from .windows_uv_tool import validate_launcher
        validate_launcher(prefix,bin_root,executable)
    elif Path(executable).resolve()!=launcher.resolve() or public_launcher.resolve()!=launcher.resolve():
        raise ValueError('This host is not running from the active uv tool installation. Restart it using that installation before updating; no global tool was changed.')
    python=Path(sys.prefix)/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
    previous={'version':__version__,'installation':str(prefix),'source':None}
    try:
        info=json.loads(metadata.distribution('amplifier-unified').read_text('direct_url.json') or '{}')
        source=info.get('url')
        if source and info.get('vcs_info',{}).get('commit_id'):
            source='git+'+source+'@'+info['vcs_info']['commit_id']
            if info.get('subdirectory'):source+='#subdirectory='+info['subdirectory']
        previous['source']=source
    except (metadata.PackageNotFoundError,ValueError):
        pass
    return uv,str(public_launcher),python,previous

async def _activate(manager, *, force=None, holds=None):
    release=manager.service.state['updates'].get('pendingApp')
    if not release:return
    release = copy.deepcopy(release)
    _require_channel(manager, release)
    await _require_composed_bootstrap(release, manager.home)
    intent = copy.deepcopy(manager.service.state['updates'].get('applicationIntent'))
    from .update_readiness import valid_update_intent
    if not valid_update_intent(intent):
        return  # Invalid saved intent is not permission for a broader sequence.
    revision=release.get('revision','')
    if not re.fullmatch('[0-9a-f]{40}',revision):raise ValueError('Invalid staged release revision')
    generation=release.get('generation')
    if generation is not None and (not isinstance(generation,str) or not re.fullmatch('[0-9a-f]{32}',generation)):
        raise ValueError('Invalid staged application generation')
    if sys.platform=='win32':
        # Recognizing a real uv installation does not qualify host replacement.
        # The fallback below uses POSIX liveness/signalling and cannot provide
        # a graceful, exact-owner Windows handoff. Refuse BEFORE drain admission,
        # promotion, reinstall, runtime cancellation or any restart helper.
        # A retained replacement/restart marker can describe an older UNKNOWN
        # effect. Never replace that account with a claim of "unchanged".
        if manager.service.state['updates'].get('pendingReplacement') or manager.service.state['updates'].get('pendingRestart'):
            if force is not None:
                from .update_restart import RestartRejected
                raise RestartRejected('The earlier application handoff still needs verification. Its outcome and work gate were preserved.')
            return
        from .windows_service import update_owner
        owner = await asyncio.to_thread(update_owner, manager.home)
        if owner is None or force is not None:
            message=('Automatic Windows application replacement is not available. '
                     'The running host and prepared candidate are unchanged. '
                     'Use a qualified manual installation handoff; restarting the '
                     'current launcher alone does not install this candidate.')
            manager.diagnostics.begin('application',revision,release.get('attemptId'),
                                      application_extras=release.get('extras'))
            manager.diagnostics.record('restart-capability','failed',
                                       errorType='RuntimeError')
            drain = manager.service.state['updates'].get('drain') or {}
            if drain.get('safeUpdate') and drain.get('phase') == 'waiting' and all(
                    release.get(key) == value for key, value in drain['target'].items()):
                # Keep the candidate for the manual installer. No replacement
                # began, so its queued work can safely return to this host.
                drain['restartRefused'] = True
                manager.wakeup.set()
            await manager.publish(phase='error',error=message,
                detail='No application pointer, installed package, worker or process was replaced. '
                       'The staged receipt is retained; automatic activation will not retry it.')
            if force is not None:
                from .update_restart import RestartRejected
                raise RestartRejected(message)
            return
    folder=manager.directory/'applications'/revision
    if generation:
        from .application_generations import directory
        folder=directory(manager.home, revision, generation)
    marker=folder/'validated.json'
    # Validate one snapshot before closing the runtime or touching the install.
    try:
        validated=json.loads(marker.read_text())
    except (FileNotFoundError,NotADirectoryError,json.JSONDecodeError):
        raise ValueError('App release must pass isolated validation before activation') from None
    if not isinstance(validated,dict) or validated.get('revision')!=revision:
        raise ValueError('App release must pass isolated validation before activation')
    from . import consumer_updates
    consumer = (consumer_updates.selected_runtime(folder, validated)
                if 'consumerBundle' in validated else None)
    if consumer is not None and validated['consumerBundle'] != release.get('consumerBundle'):
        raise ValueError('The selected consumer release changed after qualification')
    artifact = validated.get('artifact')
    if artifact is not None:
        artifacts.validate_descriptor(artifact, validated.get('version'))
        if Path(artifact['path']).parent != folder.resolve():
            raise ValueError('The qualified wheel must belong to this application generation')
    if version_tuple(validated.get('version'))!=version_tuple(release.get('latest')):
        raise ValueError('The pending release does not match its validated package')
    selected=validated.get('featureSelection')
    if selected != release.get('featureSelection') or (selected and not generation):
        raise ValueError('The pending optional feature does not match its qualified generation')
    try:
        extras=validated_extras(validated.get('extras',[]))
        if selected:
            from .app_features import validate_selection
            validate_selection(manager, selected, extras)
            extras_match=True
        else:
            extras_match=extras==installed_extras()
    except ValueError:
        extras_match=False
    if not extras_match:
        message='Optional features changed after validation. Install the update again to validate the current selection.'
        manager.diagnostics.begin('application',revision,validated.get('attemptId') or release.get('attemptId'),
                                  application_extras=validated.get('extras'))
        manager.diagnostics.record('activation-validation','failed',errorType='ValueError')
        # Removing the pending pointer lets the normal install command stage a
        # fresh candidate. Keep its receipt on disk for diagnosis, never reuse it.
        await manager.publish(phase='error',pendingApp=None,appAvailable=manager.service.state['updates'].get('application',{}).get('status')=='update' if selected else True,error=message,detail=message)
        raise ValueError(message)
    graph=None
    if generation:
        graph=components.validate_graph(validated.get('componentGraph'))
        if validated.get('generation')!=generation or components.digest(graph)!=validated.get('componentDigest'):
            raise ValueError('The component receipt does not match this application generation')
        host_graph=components.validate_graph(validated.get('hostGraph'))
        if components.digest(host_graph)!=validated.get('hostDigest') or components.installed_graph()!=host_graph:
            raise ValueError('The installed host components changed after validation; prepare a new candidate')
        if (folder/'components.txt').read_text()!=components.requirements(graph):
            raise ValueError('The component resolution changed after validation')
        if selected:
            from .app_features import require_preserved_components
            require_preserved_components(graph, host_graph)
    if force is None:
        from .update_drain import prepare
        if not await prepare(manager, release):
            return
        from .update_blockers import operation_holds
        held_configuration = operation_holds(manager.service)
    manager.diagnostics.begin('application',revision,validated.get('attemptId') or release.get('attemptId'),
                              application_extras=validated.get('extras'))
    uv,executable,installed_python,previous=await manager.diagnostics.run('target-discovery',installed_target)
    from .update_readiness import artifact_context
    previous_artifact = artifact_context(manager)
    if previous_artifact is not None:
        previous['artifact'] = previous_artifact
    helper_python=(consumer.python if consumer is not None else
        marker.parent/'tools/amplifier-unified'/('Scripts/python.exe' if os.name=='nt' else 'bin/python'))
    if not helper_python.is_file():
        raise ValueError('The validated app environment is missing; stage the release again')
    if graph is not None:
        candidate_graph=(await manager.diagnostics.run('candidate-components-recheck', consumer_updates.read_graph, process, consumer)
            if consumer is not None else await manager.diagnostics.run('candidate-components-recheck',components.read_graph,process,helper_python,
            **({'artifact': artifact} if artifact is not None else {})))
        if candidate_graph!=graph:
            raise ValueError('The candidate components changed after validation; stage a new update')
    if artifact is not None:
        from .application_generations import bootstrap_identity
        if bootstrap_identity(helper_python.parent.parent) != validated.get('installation'):
            raise ValueError('The qualified application installation changed')
    from .application_generations import active, supports, can_read_candidate
    bootstrap = Path(previous['installation']) if previous.get('installation') else Path(sys.prefix)
    can_promote = bool(generation and supports(bootstrap))
    if can_promote and (artifact is not None or consumer is not None):
        can_promote = await manager.diagnostics.run('bootstrap-artifact-compatibility',
            can_read_candidate, process, bootstrap, helper_python, validated, home=manager.home)
    if consumer is not None and not can_promote:
        raise ValueError('This launcher cannot select a complete payload; update its native installer first.')
    if sys.platform == 'win32' and (not can_promote or (artifact is None and consumer is None)):
        raise ValueError('Windows updates require an official qualified immutable app generation; '
                         'the current installation was not replaced.')
    from . import app_worker_qualification
    worker_selection = app_worker_qualification.prepared(manager.home)
    if worker_selection and worker_selection['readiness'] == 'prepared' and worker_selection != validated.get('retainedWorker'):
        # This generation was prepared or switched after staging, or an older
        # host staged this app. Recheck under the existing lifecycle owner.
        await manager.diagnostics.run('candidate-worker-start', app_worker_qualification.qualify,
            manager.home, helper_python, folder, worker_selection)
    if force is not None:
        if not can_promote:
            raise ValueError('Force restart requires a qualified immutable application generation. Wait for work to finish on this installation.')
    if artifact is not None and not can_promote:
        # A fallback reinstallation consumes bytes again. Recheck before the
        # durable replacement fence or any interruption of the serving host.
        await manager.diagnostics.run('replacement-artifact', asyncio.to_thread,
            artifacts.verify, artifact, validated['version'], revision)
    recovery = None
    if can_promote and force is None and (not selected or sys.platform == 'win32'):
        # Capture the serving graph and launch pointer BEFORE changing either.
        # In-place reinstalls have no untouched old environment to restore.
        from .app_features import running_application
        from .application_generations import bootstrap_identity
        try:
            old_pointer = active(manager.home)
            previous_runtime = consumer_updates.running_runtime(manager.home)
            old_prefix = previous_runtime.folder / 'python' if previous_runtime is not None else Path(installed_python).parent.parent
            if old_prefix.resolve() != (old_pointer['prefix'] if old_pointer else bootstrap).resolve():
                raise ValueError('The serving interpreter does not match the previous launch target')
            if old_pointer and old_pointer['bootstrap'] != bootstrap_identity(bootstrap):
                raise ValueError('The previous launch target belongs to another bootstrap')
            # Current installation owners supply recovery identity. Completed
            # manual repairs are history, not a selector for this replacement.
            running_app = running_application(manager)
            recovery = {'pointer': old_pointer, 'python': installed_python, 'extras': extras,
                'artifact': previous_artifact, 'installation': bootstrap_identity(old_prefix),
                'bootstrap': bootstrap_identity(bootstrap),
                'identity': dict(manager.running_identity),
                'graph': sorted([*host_graph, running_app], key=lambda row: row['name'])}
            if previous_runtime is not None:
                recovery['consumerBundle'] = consumer_updates.current_delivery(manager.home)
                recovery['consumerFolder'] = str(previous_runtime.folder)
        except (OSError, ValueError, metadata.PackageNotFoundError) as error:
            if sys.platform == 'win32':
                raise ValueError('Windows activation requires a verified untouched previous installation for recovery; '
                                 'the running host and launch target were not changed.') from error
            # Lack of old-host proof does not invalidate a qualified candidate,
            # but cannot authorize reopening the old host after a failed probe.
            pass
    if sys.platform == 'win32' and recovery is None:
        raise ValueError('Windows activation requires a verified untouched previous installation for recovery; '
                         'the running host and launch target were not changed.')
    async with manager.service.lock:
        if force is not None:
            from .update_restart import require
            require(manager, force)
        if force is None and manager.app_busy():
            return
        state = manager.service.state['updates']
        if state.get('pendingApp') != release or state.get('applicationIntent') != intent:
            return  # External validation did not qualify a replacement target/intent.
        _require_channel(manager, release)
        if force is None:
            from .update_blockers import retain_operation_holds
            try:
                retain_operation_holds(manager.service, held_configuration, holds)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                state['error'] = ('Automatic restart is paused because Amplifier cannot confirm earlier work has finished. '
                                  'The current app is kept.')
                manager._derive_state()
                manager.service._publish_changes(globals={'updates'})
                return  # No recovery, interruption, candidate discard or effect.
        if selected:
            # Candidate and target probes await external processes. Recheck the
            # serving baseline after those waits, at final activation admission.
            validate_selection(manager, selected, extras)
            if components.installed_graph()!=host_graph:
                raise ValueError('The serving components changed during activation; qualify a new feature candidate')
        replacement = {'version':validated['version'], 'revision':revision,
            'attemptId':manager.diagnostics.state['attemptId'],
            'sourceInstanceId':manager.running_identity['instanceId'], 'requestedAt':time.time()}
        if intent is not None:
            replacement['updateIntent'] = intent
        if graph is not None:
            replacement['qualification'] = {'app':next(row for row in graph if row['name']=='amplifier-unified'),
                'extras':extras, 'dependencyDigest':components.digest([row for row in graph if row['name']!='amplifier-unified'])}
            if artifact is not None:
                replacement['qualification']['artifact'] = artifact
            if consumer is not None:
                replacement['qualification']['consumerBundle'] = validated['consumerBundle']
        if selected:
            replacement.update(featureSelection=selected, dependencyDigest=replacement['qualification']['dependencyDigest'])
        if force is not None:
            replacement['forceRestart'] = {key: force[key] for key in ('hostInstanceId', 'revision', 'generation', 'attemptId')}
        # Persist this marker before uv can change the active environment. Every
        # error, cancellation and process exit must retain the admission fence.
        if force is None:
            from .update_drain import begin_replacement
            begin_replacement(manager, release)
        from .update_health import claim_replacement
        manager._replacing = replacement['attemptId']
        claim_replacement(manager._replacing)
        # Final admission passed. An earlier pause text (a hold that could not
        # be confirmed, then could) no longer describes this attempt.
        manager.service.state['updates'].update(phase='activating',pendingReplacement=replacement,error=None,detail='Installing the app update and restarting…')
        manager._derive_state()
        manager.service._publish_changes(globals={'updates'})
        if recovery is not None:
            recovery['replacement'] = copy.deepcopy(replacement)
    promoted = None
    try:
        if force is not None:
            # The durable replacement gate precedes interruption. Runtime.close
            # fences preparations, drains owned workers and records shutdown; it
            # never clears checkout uncertainty or resubmits accepted inputs.
            await manager.diagnostics.run('forced-runtime-stop', manager.service.runtime.close)
            runtime = manager.service.runtime
            if (getattr(runtime, 'workers', None) or getattr(runtime, '_preparations', None)
                    or getattr(runtime, 'has_pending_operations', lambda: False)()):
                raise RuntimeError('Runtime shutdown was not confirmed; the update remains fenced.')
        if selected:
            from .app_features import record
            await record(manager, selected['requestId'], 'activating', detail='Installing the qualified same-app feature addition.')
        manager.diagnostics.sync('recovery-record',write_private,manager.directory/'previous-app.json',json.dumps(previous))
        resolution_args=['--overrides',str(folder/'components.txt'),
                         '--with-requirements',str(folder/'components.txt')] if graph is not None else []
        from .application_generations import promote
        # Boot the tested generation first, keeping the previous bootstrap for
        # recovery. Post-ack maintenance then settles it at the stable location.
        if can_promote:
            target = manager.diagnostics.sync('replacement-promote', promote, manager.home, validated, bootstrap)
            promoted = target
            from .application_generations import executable as generation_executable
            from .consumer_setup_operations import _settled_thread
            expected_replacement = copy.deepcopy(replacement)
            # A complete payload read must not block health/Cancel or outlive
            # the replacement owner when it is cancelled.
            installed_python = await manager.diagnostics.run('replacement-executable',
                _settled_thread, generation_executable, target)
            async with manager.service.lock:
                state = manager.service.state['updates']
                if (state.get('pendingReplacement') != expected_replacement
                        or state.get('pendingRestart') or active(manager.home) != target):
                    raise ValueError('The application launch target or replacement changed during verification')
        else:
            await manager.diagnostics.run('replacement-install',process,uv,'tool','install','--force',*resolution_args,install_requirement(release['revision'],extras,artifact),env=git_environment(),timeout=900)
            # The serving interpreter may belong to an older active generation.
            # uv replaced the public bootstrap, so verify that actual destination.
            installed_python = bootstrap / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        replacement_options = {}
        if consumer is not None:
            replacement_options = {'env': {**os.environ, **consumer.environment()}}
        output=await manager.diagnostics.run('replacement-probe',process,installed_python,*(['-B'] if consumer is not None else []),'-I','-c',PROBE,*extras,**replacement_options,timeout=30)
        installed=verified_version(manager,output,validated['version'],'replacement-version')
        if graph is not None:
            replacement_graph=(await manager.diagnostics.run('replacement-components', consumer_updates.read_graph, process, consumer)
                if consumer is not None else await manager.diagnostics.run('replacement-components',components.read_graph,process,installed_python,
                **({'artifact': artifact} if artifact is not None else {})))
            if replacement_graph!=graph:
                raise ValueError('Installed components do not match the qualified application generation')
    except asyncio.CancelledError:
        if selected:
            await record(manager, selected['requestId'], 'interrupted', detail='Installation was interrupted and its outcome is unknown. Work remains paused until the qualified installation is verified on a new host.')
        await manager.publish(phase='interrupted',pendingApp=None,error='Application installation was interrupted. Its files may have changed; work remains paused. Repair the qualified installation and restart before verification.',
                              detail='The replacement outcome is unknown. No installation or conversation work will be replayed.')
        raise
    except Exception as error:
        from .update_diagnostics import exception_type
        last=manager.diagnostics.state.get('latest',{})
        phase=last.get('phase','activation')
        if last.get('status')!='failed':
            manager.diagnostics.record(phase,'failed',errorType=exception_type(error))
        if promoted is not None and recovery is not None:
            try:
                if await restore_promoted_application(manager, promoted, recovery, bootstrap):
                    return
            except asyncio.CancelledError:
                await manager.publish(phase='interrupted', pendingApp=None,
                    error='Application recovery was interrupted. Work remains paused until the installation and launch target are verified.',
                    detail='No installation or conversation work was replayed.')
                raise
            except Exception as recovery_error:
                # Keep both the original probe failure and recovery failure.
                # An unknown restore never grants runtime admission.
                manager.diagnostics.record('replacement-recovery', 'failed',
                                           errorType=exception_type(recovery_error))
        if selected:
            await record(manager, selected['requestId'], 'error', detail='Feature replacement could not be verified. Its files may have changed; work remains paused until a new host proves the qualified installation.')
        await manager.publish(phase='error',pendingApp=None,error='Application update failed during '+phase.replace('-',' ')+'. Its files may have changed; work remains paused. Review the diagnostic receipt and repair the qualified installation before restarting.',
                              detail='The replacement outcome is unknown. Package presence is not verified installation success.')
        return
    # Keep the work gate closed until this process exits. Publishing installed
    # here would permit a new conversation between the helper spawn and SIGTERM.
    manager.diagnostics.clear_failure()
    await manager.publish(phase='activating',pendingApp=None,pendingReplacement=None,appAvailable=False,error=None,
        pendingRestart={'version':validated['version'],'revision':revision,'attemptId':manager.diagnostics.state['attemptId'],
                        **({'generation': generation} if sys.platform == 'win32' else {}),
                        'sourceInstanceId':manager.running_identity['instanceId'],'requestedAt':time.time(),
                        **({'updateIntent': intent} if intent is not None else {}),
                        **({'forceRestart':replacement['forceRestart']} if 'forceRestart' in replacement else {}),
                        **({'qualification':replacement['qualification']} if 'qualification' in replacement else {}),
                        **({'featureSelection':selected,'dependencyDigest':components.digest([row for row in graph if row['name']!='amplifier-unified'])} if selected else {})},detail='Application installed. Restarting the local host…')
    if selected:
        await record(manager, selected['requestId'], 'restart_pending', detail='Feature installed; awaiting the restarted host and exact component validation.')
    # A generated systemd unit or launchd agent owns its process lifecycle.
    # Asking it to restart avoids racing its restart policy with a second
    # detached process spawned by this in-process updater.
    from .deployment_service import current_process_is_unit_managed
    if current_process_is_unit_managed(manager.home):
        await request_managed_restart(manager, **({'recovery': recovery} if sys.platform == 'win32' else {}))
        return
    # A tiny stdlib helper waits until this host releases its port, then starts
    # the already-verified launcher. It does not execute a shell command.
    options=manager.diagnostics.sync('restart-configuration',restart_arguments,manager,executable)
    helper=manager.directory/'restart.py'
    manager.diagnostics.sync('restart-helper-file',write_private,helper,'''import json,os,subprocess,sys,time
parent=int(sys.argv[1]);args=json.loads(sys.argv[2]);logpath=sys.argv[3]
for _ in range(120):
 try: os.kill(parent,0)
 except OSError: break
 time.sleep(.5)
else: raise SystemExit('Old host did not exit')
with open(logpath,'a') as log:
 os.chmod(logpath,0o600)
 subprocess.Popen(args,start_new_session=True,stdout=log,stderr=log)
''')
    from .host.config import worker_environment
    try:
        await manager.diagnostics.run('restart-helper',asyncio.create_subprocess_exec,str(helper_python),str(helper),str(os.getpid()),json.dumps(options),str(manager.directory/'restart.log'),start_new_session=True,stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL,env=worker_environment())
    except (OSError,ValueError):
        await manager.publish(phase='activating',error='The update installed, but its restart helper could not start. Restart Amplifier Unified from the terminal.',
                              detail='Waiting for a healthy restarted host. New work remains paused.')
        return
    import signal
    manager.diagnostics.record('restart-request','succeeded')
    os.kill(os.getpid(),signal.SIGTERM)


async def restore_promoted_application(manager, promoted, recovery, bootstrap):
    """Verify the untouched serving installation before undoing its promotion."""
    from .application_generations import bootstrap_identity, restore
    from .app_features import running_application
    from .update_diagnostics import probe_record

    python = recovery['python']
    extras = recovery['extras']
    previous_runtime = None
    probe_options = {}
    if recovery.get('consumerBundle'):
        from .consumer_updates import running_runtime, current_delivery
        previous_runtime = running_runtime(manager.home)
        if (previous_runtime is None or str(previous_runtime.folder) != recovery.get('consumerFolder')
                or current_delivery(manager.home) != recovery['consumerBundle']):
            raise ValueError('The previous consumer installation changed during recovery')
        probe_options = {'env': {**os.environ, **previous_runtime.environment()}}
    output = await manager.diagnostics.run('replacement-previous-probe', process,
        python, *(['-B'] if previous_runtime is not None else []), '-I', '-c', PROBE, *extras, **probe_options, timeout=30)
    report = probe_record(output)
    if (not report or report.get('ok') is not True or report.get('stage') != 'complete'
            or report.get('isolated') is not True or report.get('packageInEnvironment') is not True):
        manager.diagnostics.record('replacement-previous-probe', 'failed', errorType='ValueError')
        raise ValueError('The previous installation did not pass isolated verification')
    verified_version(manager, output, recovery['identity']['version'], 'replacement-previous-version')
    if previous_runtime is not None:
        from .consumer_updates import read_graph
        graph = await manager.diagnostics.run('replacement-previous-components', read_graph, process, previous_runtime)
    else:
        graph = await manager.diagnostics.run('replacement-previous-components', components.read_graph,
            process, python, **({'artifact': recovery['artifact']} if recovery['artifact'] is not None else {}))
    async with manager.service.lock:
        state = manager.service.state['updates']
        if (state.get('pendingReplacement') != recovery['replacement'] or state.get('pendingRestart')
                or manager.running_identity != recovery['identity']
                or installed_extras() != extras
                or bootstrap_identity(previous_runtime.folder / 'python' if previous_runtime is not None else Path(python).parent.parent) != recovery['installation']
                or graph != recovery['graph']
                or sorted([*components.installed_graph(), running_application(manager)],
                          key=lambda row: row['name']) != recovery['graph']):
            manager.diagnostics.record('replacement-previous-components', 'failed', errorType='ValueError')
            raise ValueError('The serving installation or replacement changed during recovery')
        manager.diagnostics.sync('replacement-restore', restore, manager.home, promoted,
                                 recovery['pointer'], bootstrap, expected_bootstrap=recovery['bootstrap'])
        # Pointer and old installation are now verified; retain the failed
        # update, and let ordinary drain settlement release only unsent inputs.
        before = copy.deepcopy(state)
        state.update(phase='error', pendingApp=None, pendingReplacement=None, appAvailable=True,
            error='The application update could not be verified. The previous application was verified and restored.',
            detail='The verified previous application was restored and is usable. Review update diagnostics before trying the update again.')
        try:
            manager._derive_state()
            manager.service._publish_changes(globals={'updates'})
        except BaseException:
            state.clear()
            state.update(before)
            raise  # An unconfirmed state commit must not open this host's gate.
        manager._storage_policy_due = True
    manager.wakeup.set()
    return True


def _uv_settlement_witness(prefix, folder, artifact):
    """Bound graph/receipt metadata once; final admission only stats these paths."""
    from .runtime_environment_retention import stat_witness
    paths = {prefix, prefix / 'lib', prefix / 'pyvenv.cfg', folder / 'validated.json',
             folder / 'components.txt', Path(artifact['path'])}
    for library in (prefix / 'lib').glob('python*'):
        site = library / 'site-packages'
        paths.update((library, site))
        for info in site.glob('*.dist-info'):
            paths.update((info, info / 'METADATA', info / 'direct_url.json'))
            if len(paths) > 8192:
                raise ValueError('Application metadata exceeds its inspection bound')
    return {'witnesses': [[str(path), stat_witness(path)] for path in sorted(paths)]}


async def settle_uv_running(manager):
    """Finish a healthy promoted uv update at its ordinary stable tool location.

    A stays rollback until B's first authenticated restart acknowledgement. Only
    then may uv recreate A with B's exact wheel and dependency graph. The serving
    B is never relocated or changed. An uncertain uv write keeps the ordinary
    replacement fence; no automatic install or restart request is replayed.
    """
    from . import application_generations as generations, deployment_service as services
    from . import update_retention as retention, consumer_installation
    from .application_retention import _read
    from .consumer_setup_operations import _settled_thread
    from .runtime_environment_retention import references_unchanged
    from .shared_state import shared_state_home
    from .update_blockers import operation_holds, retain_operation_holds
    if (sys.platform not in {'linux', 'darwin'}
            or os.path.lexists(manager.home / consumer_installation.BINDING)
            or not os.path.lexists(manager.home / 'updates/application-active.json')
            or retention.maintenance_blocked(manager) or manager.app_blockers()):
        return False
    identity = dict(manager.running_identity)
    state = manager.service.state['updates']
    result = copy.deepcopy(state.get('applicationResult') or {})
    intent = copy.deepcopy(state.get('applicationIntent'))
    if (result.get('phase') != 'restart-ack'
            or any(result.get(key) != identity.get(key) for key in ('version', 'revision'))):
        return False
    admitted = False
    holds = ExitStack()
    try:
        async with manager.service.lock:
            if manager.app_blockers():
                return False
            held_configuration = operation_holds(manager.service)
        selected = generations.active(manager.home)
        prefix = Path(sys.prefix).resolve()
        if (not selected or selected.get('consumerBundle') or selected['prefix'] != prefix
                or not Path(__file__).resolve().is_relative_to(prefix)
                or any(selected.get(key) != identity.get(key) for key in ('version', 'revision'))
                or not services.current_process_is_unit_managed(manager.home)):
            return False
        pointer = generations.binding_bytes(manager.home)
        uv, launcher, python, previous = await installed_target()
        stable = Path(previous['installation'])
        base_python = Path(sys._base_executable).resolve()
        if (not uv or stable.resolve() != stable or stable == prefix
                or prefix.is_relative_to(stable) or stable.is_relative_to(prefix)
                or Path(python) != prefix / 'bin/python' or not base_python.is_file()
                or base_python.is_relative_to(stable)
                or generations.bootstrap_identity(stable) != selected['bootstrap']):
            return False
        registration = services.registration(manager.home)
        if not services.registration_targets(registration[1], home=manager.home,
                launcher=Path(launcher), workspace=Path(manager.service.default_workspace),
                ownership=shared_state_home()):
            return False
        folder = selected['folder']
        validated = json.loads(_read(folder / 'validated.json'))
        artifact = validated.get('artifact')
        # Old VCS-only stages have no official wheel identity to reproduce.
        # Keep them untouched until a normal official application update.
        if artifact is None:
            return False
        artifacts.validate_descriptor(artifact, identity['version'])
        if Path(artifact['path']).parent != folder:
            raise ValueError('The qualified wheel belongs to another generation')
        graph = components.validate_graph(validated['componentGraph'])
        extras = validated_extras(validated['extras'])
        installation = generations.bootstrap_identity(prefix)
        if (validated.get('installation') != installation
                or validated['componentDigest'] != components.digest(graph)
                or extras != installed_extras()
                or _read(folder / 'components.txt').decode() != components.requirements(graph)):
            raise ValueError('The running application qualification changed')
        app = next((row for row in graph if row['name'] == 'amplifier-unified'), {})
        if (app.get('url') != SOURCE or app.get('revision') != identity['revision']
                or app.get('version') != identity['version']
                or app.get('delivery') != {key: artifact[key] for key in ('url', 'sha256')}):
            raise ValueError('The running app differs from its official release')
        if not os.path.lexists(artifact['path']):
            restored = await artifacts.prepare(folder, identity['version'], identity['revision'],
                delivery={key: artifact[key] for key in ('url', 'sha256')})
            if restored != artifact:
                raise ValueError('The retained release artifact changed')
        await _settled_thread(artifacts.verify, artifact, identity['version'], identity['revision'])
        witness = await _settled_thread(_uv_settlement_witness, prefix, folder, artifact)
        output = await process(python, '-I', '-c', PROBE, *extras, timeout=30)
        verified_version(manager, output, identity['version'], 'settlement-current-version')
        if await components.read_graph(process, python, artifact=artifact) != graph:
            raise ValueError('The serving components differ from their qualification')
        workspaces = retention.workspace_paths(manager)
        references = await retention._probe('application-references',
            {'home': str(manager.home), 'workspaces': workspaces, 'paths': [str(stable)]}, timeout=45)
        if references['protected']:
            return False
        target = {'version': identity['version'], 'revision': identity['revision'],
            'attemptId': uuid.uuid4().hex, 'sourceInstanceId': identity['instanceId'], 'requestedAt': time.time(),
            'stableInstallation': {**installation, 'prefix': str(stable)},
            'qualification': {'app': app, 'extras': extras, 'artifact': artifact,
                'dependencyDigest': components.digest([row for row in graph if row['name'] != 'amplifier-unified'])}}
        async with manager.service.runtime_lifecycle():
            async with manager.lock:
                if retention.maintenance_blocked(manager, owned_lock=True) or manager.app_blockers():
                    return False
                if await retention._probe('application-processes', {'paths': [str(stable)]}, timeout=15):
                    return False
                async with manager.service.lock:
                    state = manager.service.state['updates']
                    if (retention.maintenance_blocked(manager, owned_lock=True) or manager.app_blockers()
                            or manager.running_identity != identity or state.get('applicationResult') != result
                            or state.get('applicationIntent') != intent or installed_extras() != extras
                            or retention.workspace_paths(manager) != workspaces
                            or not references_unchanged(references) or not references_unchanged(witness)
                            or generations.binding_bytes(manager.home) != pointer
                            or generations.active(manager.home) != selected
                            or generations.bootstrap_identity(stable) != selected['bootstrap']
                            or services.registration(manager.home) != registration):
                        return False
                    try:
                        retain_operation_holds(manager.service, held_configuration, holds)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                        return False
                    manager.diagnostics.begin('application', identity['revision'], target['attemptId'],
                        application_extras=extras)
                    from .update_health import claim_replacement
                    manager._replacing = target['attemptId']
                    claim_replacement(manager._replacing)
                    state.update(phase='activating', pendingReplacement=copy.deepcopy(target), error=None,
                        detail='Finishing the application update, then restarting Amplifier.')
                    admitted = True
                    manager._derive_state()
                    manager.service._publish_changes(globals={'updates'})
                # venv scripts and uv receipts name their installation directory.
                # Recreate through uv; never move/copy B or link its installed files.
                env = {**git_environment(), 'UV_TOOL_DIR': str(stable.parent),
                    'UV_TOOL_BIN_DIR': str(Path(launcher).parent), 'UV_NO_CONFIG': '1', 'UV_NO_PROGRESS': '1'}
                await manager.diagnostics.run('settlement-install', process, uv, 'tool', 'install', '--force',
                    '--python', str(base_python), '--link-mode', 'copy',
                    '--overrides', str(folder / 'components.txt'), '--with-requirements', str(folder / 'components.txt'),
                    install_requirement(identity['revision'], extras, artifact), env=env, timeout=900)
                stable_python = stable / 'bin/python'
                output = await manager.diagnostics.run('settlement-probe', process,
                    stable_python, '-I', '-c', PROBE, *extras, timeout=30)
                verified_version(manager, output, identity['version'], 'settlement-version')
                actual = await manager.diagnostics.run('settlement-components', components.read_graph,
                    process, stable_python, artifact=artifact)
                if actual != graph or generations.bootstrap_identity(stable) != target['stableInstallation']:
                    raise ValueError('The stable installation differs from the qualified app')
                async with manager.service.lock:
                    if (manager.service.state['updates'].get('pendingReplacement') != target
                            or manager.running_identity != identity or not references_unchanged(witness)
                            or services.registration(manager.home) != registration
                            or generations.binding_bytes(manager.home) != pointer):
                        raise ValueError('The installation changed before the final restart')
                    generations.settle_at_bootstrap(manager.home, selected,
                        selected['bootstrap'], target['stableInstallation'])
                    manager.service.state['updates'].update(pendingReplacement=None,
                        pendingRestart=copy.deepcopy(target), phase='activating', error=None)
                    manager._derive_state()
                    manager.service._publish_changes(globals={'updates'})
                await request_managed_restart(manager)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError, asyncio.CancelledError) as error:
        if admitted:
            from .update_diagnostics import exception_facts
            manager.diagnostics.record('settlement', 'failed', **exception_facts(error))
            await manager.publish(phase='interrupted' if isinstance(error, asyncio.CancelledError) else 'error',
                error='The final application installation could not be confirmed. Work remains paused until the installation is repaired and restarted.',
                detail='No installation or conversation work will be replayed.')
        if isinstance(error, asyncio.CancelledError):
            raise
        return admitted
    finally:
        holds.close()


async def verify_uv_settlement(manager, target):
    """Only the stable successor may acknowledge this same-version restart."""
    if 'stableInstallation' not in target:
        return True
    from . import application_generations as generations, deployment_service as services, consumer_installation
    try:
        proof = target['stableInstallation']
        prefix = Path(sys.prefix).resolve()
        if (sys.platform not in {'linux', 'darwin'} or not isinstance(proof, dict)
                or set(proof) != {'prefix', 'digest'} or str(prefix) != proof['prefix']
                or not Path(__file__).resolve().is_relative_to(prefix)
                or os.path.lexists(manager.home / consumer_installation.BINDING)
                or generations.binding_bytes(manager.home) is not None
                or generations.bootstrap_identity(prefix) != proof
                or not services.current_process_is_unit_managed(manager.home)):
            return False
        uv, _, python, previous = await installed_target()
        return bool(uv and Path(previous['installation']) == prefix and Path(python) == prefix / 'bin/python'
            and generations.bootstrap_identity(prefix) == proof
            and generations.binding_bytes(manager.home) is None)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return False


async def request_managed_restart(manager, *, recovery=None):
    """Queue an OS-owned restart; only a ready successor confirms completion.

    A service manager can stop this process before its client receives a reply.
    A signal, timeout, or cancelled await therefore leaves the request outcome
    unknown, not successful or rejected. The durable marker and work gate
    survive every outcome of the handoff.
    """
    from .deployment_service import managed_restart_command, prepare_managed_shutdown
    from .update_diagnostics import CommandFailure, exception_type

    marker=dict(manager.service.state['updates']['pendingRestart'])
    marker.update(requestStatus='requesting')
    await manager.publish(phase='activating',pendingRestart=marker)
    command_id=uuid.uuid4().hex
    manager.diagnostics.record('service-restart-request','started',commandId=command_id)
    started=time.monotonic()
    dispatched=False
    try:
        await asyncio.to_thread(prepare_managed_shutdown,manager.home)
        if sys.platform == 'win32':
            from .windows_service import request_update_restart
            target = {key: marker[key] for key in ('revision', 'generation', 'attemptId')}
            dispatched = True
            await asyncio.to_thread(request_update_restart, manager.home, target, recovery)
            result = None
        else:
            command=managed_restart_command()
            dispatched=True
            result=await process(*command,timeout=30)
    except BaseException as error:
        if not isinstance(error,(Exception,asyncio.CancelledError)):raise
        facts={'durationMs':round((time.monotonic()-started)*1000),'errorType':exception_type(error)}
        facts.update(getattr(error,'diagnostic_facts',{}))
        exit_code=facts.get('exitCode')
        rejected=not dispatched or (isinstance(error,CommandFailure) and type(exit_code) is int and exit_code>0) or (isinstance(error,OSError) and not isinstance(error,TimeoutError))
        status='rejected' if rejected else 'uncertain'
        marker.update(requestStatus=status)
        manager.diagnostics.record('service-restart-request','failed' if rejected else status,commandId=command_id,**facts)
        await manager.publish(phase='activating',pendingRestart=marker,
            error=('The app installed, but the managed restart request was rejected. Run amplifier-unified service restart.' if rejected else None),
            detail=('Waiting for a healthy restarted host. New work remains paused.' if rejected else
                    'Restart request confirmation was interrupted. Waiting for a healthy restarted host; new work remains paused. If it does not reconnect, run amplifier-unified service restart.'))
        if isinstance(error,asyncio.CancelledError):raise
        return
    marker.update(requestStatus='accepted')
    facts={'durationMs':round((time.monotonic()-started)*1000),**getattr(result,'diagnostic_facts',{})}
    manager.diagnostics.record('service-restart-request','accepted',commandId=command_id,**facts)
    await manager.publish(phase='activating',pendingRestart=marker,error=None,
        detail='The service manager accepted the restart request. Waiting for the updated host to become ready…')


def restart_arguments(manager, executable):
    """Preserve effective CLI overrides without rewriting persistent deployment settings."""
    from .deployment import load_server_config, validate_server
    config=getattr(manager.service,'server_config',None)
    config=validate_server(config) if config is not None else load_server_config(manager.home)
    options=[executable,'--no-open','--port',str(manager.service.port),'--data-dir',str(manager.home),
             '--workspace',manager.service.default_workspace,'--session-ttl',str(config['session_ttl_seconds'])]
    for bind in config['bind']:options.extend(['--bind',bind])
    for origin in config['public_origins']:options.extend(['--public-origin',origin])
    if config['tls']['method']!='none':
        for field in ('cert','key'):
            if config['tls'][field]:options.extend(['--tls-'+field,config['tls'][field]])
    return options
