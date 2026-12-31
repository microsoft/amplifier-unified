"""Public GitHub release channel; candidate tool installation is isolated."""
import asyncio
import copy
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
from . import review_mode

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
    if not isinstance(value, str):
        return None
    match=re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)',value)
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
            if pending_app and supersedes_staged(release, pending_app):
                manager.wakeup.set()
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
    if review_mode.active(__version__):
        return {'id':'application','label':'Amplifier Unified','kind':'app',
                'current':__version__,'repository':SOURCE,'channel':'unpublished-review',
                'canInstall':False,'status':'unsupported','detail':review_mode.DETAIL,
                'releaseNotes':history()}
    try:
        editable=bool(json.loads(metadata.distribution('amplifier-unified').read_text('direct_url.json') or '{}').get('dir_info',{}).get('editable'))
    except (metadata.PackageNotFoundError,ValueError,TypeError):
        editable=False
    return {'id':'application','label':'Amplifier','kind':'app','current':__version__,'repository':SOURCE,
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


def _windows_native_comparison(recipe, shell, saved, installed, desktop, release_channels):
    if shell is not None:
        floor = saved.get('shellSelection') or {}
        if shell['sequence'] < floor.get('shellSequence', 0):
            return 'ahead'
        desktop.shell_release_selection(shell, previous=saved)
        return release_channels.compare_shell(shell, installed=installed)
    floor = saved.get('releaseSelection') or {}
    if recipe['sequence'] < floor.get('sequence', 0):
        return 'ahead'
    desktop.release_selection(recipe, previous=saved)
    return release_channels.compare_native(recipe, installed=installed)


def native_application(recipe, *, home=None, shell=None):
    """Observe this installation's native app at a check boundary, never a render.

    The host and desktop have different installed identities. This observation
    reads the setup-owned inventory, not a viewer's version or the host receipt.
    Full file verification belongs to the later explicit replacement operation.
    """
    native = shell if shell is not None else recipe.get('native')
    if sys.platform not in {'win32', 'linux'} or native is None:
        return None
    if sys.platform == 'linux':
        from .consumer_online_setup import native_application as observe
        from .host.config import app_home
        try:
            return observe(recipe, home=Path(home) if home is not None else app_home(), shell=shell)
        except (ValueError, KeyError, TypeError, RuntimeError, OSError):
            return {'id': 'native-application', 'name': 'Amplifier desktop app',
                    'latest': native['version'], 'status': 'unverified', 'updateAvailable': False,
                    'detail': 'The desktop app installed on this computer has not been verified.'}
    from . import release_channels, windows_consumer_desktop as desktop
    from .host.config import app_home
    from .windows_consumer_paths import from_home
    observed = {'id': 'native-application', 'name': 'Amplifier desktop app',
                'latest': native['version'], 'status': 'unverified',
                'updateAvailable': False,
                'detail': 'The desktop app installed on this computer has not been verified.'}
    try:
        root = from_home(Path(home) if home is not None else app_home())
        complete = desktop.installed_completion(root)
        saved = complete.get('desktop') if complete is not None else None
        if saved is None:
            if (complete is not None and type(complete.get('schema')) is int
                    and complete['schema'] == 1 and complete.get('packaged') is True
                    and not os.path.lexists(root / desktop.FOLDER)):
                return None  # Setup explicitly completed a service-only installation.
            # Missing evidence or unexpected files never authorize adding or
            # removing a desktop, or claiming a service-only installation.
            return observed
        installed = {key: saved[key] for key in desktop.SELECTION_FIELDS}
        desktop.verified(root, installed, contents=False)
        comparison = _windows_native_comparison(recipe, shell, saved, installed, desktop, release_channels)
        return {**observed, 'current': installed['version'], 'source': installed['source'],
                'target': installed['target'], 'manifestSha256': installed['manifestSha256'],
                'status': 'current' if comparison == 'ahead' else comparison,
                'releaseBehind': comparison == 'ahead', 'updateAvailable': comparison == 'update',
                'detail': ('A desktop app update is available. The service can keep running.'
                           if comparison == 'update' else
                           'The installed desktop app is newer than this channel.'
                           if comparison == 'ahead' else 'The desktop app is up to date for this channel.')}
    except (ValueError, KeyError, RuntimeError, OSError):
        # Native observation must not erase independently verified host updates
        # or publish private paths/exception text as current status.
        return observed


def native_update_pending(manager):
    """Only the current original request asks the existing loop for observation."""
    previous = manager.service.state['updates'].get('nativeUpdate')
    return bool(sys.platform in {'win32', 'linux'} and not manager.closed and not manager.service.closed
        and isinstance(previous, dict) and isinstance(previous.get('operation'), str)
        and re.fullmatch('[a-f0-9]{32}', previous['operation'])
        and previous.get('status') in {'preparing', 'ready', 'native-ready', 'unknown'})


def _native_setup_owner():
    if sys.platform == 'win32':
        from . import consumer_online_windows as owner
    elif sys.platform == 'linux':
        from . import consumer_online_setup as owner
    else:
        raise ValueError('This platform uses its native application updater.')
    return owner


async def observe_native_update(manager, *, completion_only=False):
    """Settle the current original; a completed historical request does no IO.

    Explicit checks may verify ready staging. The ordinary owner loop reads only
    bounded original receipts until there is a terminal record worth verifying.
    Neither path continues an extractor, replaces files or retries an operation.
    """
    if not native_update_pending(manager):
        return False
    if completion_only:
        # Native preparation/check already owns this lock and publishes its own
        # result. Do not queue background reads behind it or inspect half a stage.
        if manager.lock.locked():
            return False
        async with manager.lock:
            return await _observe_native_update(manager, completion_only=True)
    return await _observe_native_update(manager, completion_only=False)


async def _observe_native_update(manager, *, completion_only):
    from .release_channel_settings import selected as selected_channel
    owner = _native_setup_owner()
    previous = dict(manager.service.state['updates']['nativeUpdate'])
    channel = selected_channel(manager.service)
    application = manager.service.state['updates'].get('application', {})
    checked_channel = application.get('channel')
    recipe = copy.deepcopy((application.get('consumerBundle') or {}).get('recipe'))
    native = None
    witness = None

    def current_request():
        state = manager.service.state['updates']
        return (not manager.closed and not manager.service.closed
            and state.get('nativeUpdate') == previous)

    def current_selection():
        application = manager.service.state['updates'].get('application', {})
        return (selected_channel(manager.service) == channel and application.get('channel') == checked_channel
            and (application.get('consumerBundle') or {}).get('recipe') == recipe)

    try:
        if completion_only:
            candidate = await asyncio.to_thread(owner.read_native_update_completion, manager.home, previous['operation'])
            if candidate is None or not current_request():
                return False
            if candidate['channel'] != previous.get('channel'):
                raise ValueError('The original native channel changed.')
            if previous.get('requestSha256') not in {None, candidate['requestSha256']}:
                raise ValueError('The original native stage changed.')
            witness = (previous.get('requestId'), previous['operation'], candidate['channel'],
                       candidate['requestSha256'], candidate['receiptSha256'])
            if getattr(manager, '_native_completion_observed', None) == witness:
                return False
            # One exact terminal receipt warrants one existing full verification.
            # A failed verification never turns into a full scan on every tick;
            # changed receipts or a new explicit Check have their own boundary.
            result = await asyncio.to_thread(owner.verify_native_update_completion, manager.home, previous['operation'])
            if result.get('requestSha256') != candidate['requestSha256']:
                raise ValueError('The native result differs from its original stage.')
        else:
            result = await owner.observe_native_update(manager.home, previous['operation'])
        current = {key: result[key] for key in
                   ('status', 'readyToExit', 'requestSha256', 'message') if key in result}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        current = {'status': 'unknown', 'readyToExit': False,
                   'message': 'The desktop update has not confirmed its result. Its original request was kept.'}
    if (completion_only and current.get('status') == 'installed' and recipe is not None
            and checked_channel == channel and current_request() and current_selection()):
        # This is a current selected-channel comparison, not the original
        # operation's outcome. Losing it cannot undo verified completion.
        try:
            native = await asyncio.to_thread(
                native_application, recipe, home=manager.home, shell=previous.get('shellSelection'))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            native = None
    # Settings and replacement can change while disk work or publication waits.
    # Guard and publish together under the existing state owner, not before await.
    async with manager.service.lock:
        if not current_request():
            return False
        if current.get('status') != 'installed' and not current_selection():
            return False
        if witness is not None:
            manager._native_completion_observed = witness
        if not current_selection():
            native = None  # Installed is a fact; a newer channel comparison is separate.
        state = manager.service.state['updates']
        update = {**previous, **current}
        application = state.get('application', {})
        if update == previous and (native is None or native == application.get('native')):
            return False
        state['nativeUpdate'] = update
        if native is not None:
            application = {**application, 'native': native}
            state['application'] = application
            state['items'] = [application if row.get('id') == 'application' else row for row in state.get('items', [])]
        manager._derive_state()
        manager.service._publish_changes(globals={'updates', 'settings'})
    return current.get('status') == 'installed'


def native_update_request(manager, request_id):
    """Capture the desktop part of the ordinary installation Update.

    Saved with the service intent in the existing update state. Later component
    checks may replace that intent, but cannot retarget this captured recipe.
    Setup's original stage/finish records still own replacement and completion.
    """
    state = manager.service.state['updates']
    application = state.get('application') or {}
    native = application.get('native')
    if sys.platform not in {'win32', 'linux'} or not isinstance(native, dict):
        return None  # A service-only installation never acquires a desktop.
    if (state.get('nativeUpdate') or {}).get('status') in {
            'waiting-for-service', 'preparing', 'ready', 'native-ready', 'unknown'}:
        return None  # Preserve and observe the original, never resubmit it.
    from .release_channel_settings import selected as selected_channel
    delivery = application.get('consumerBundle')
    result = {'requestId': request_id, 'readyToExit': False,
              'channel': selected_channel(manager.service)}
    if (native.get('status') not in {'current', 'update'} or not isinstance(delivery, dict)
            or not isinstance(delivery.get('recipe'), dict)):
        return {**result, 'status': 'unavailable',
                'message': 'Check for updates to verify this installation’s desktop app.'}
    operation = request_id if isinstance(request_id, str) and re.fullmatch('[a-f0-9]{32}', request_id) else uuid.uuid4().hex
    shell = application.get('shellSelection')
    return {**result, 'operation': operation, 'delivery': copy.deepcopy(delivery),
            **({'shellSelection': copy.deepcopy(shell)} if isinstance(shell, dict) else {}),
            'status': 'waiting-for-service',
            'message': 'Updating this installation. The desktop app follows its service update.'}


async def stage_native_application(manager):
    """Continue one saved Update once its exact host and launcher are settled.

    This is preparation, not completion or permission to close an app. An absent
    native viewer leaves the same ready operation for its next explicit reopen.
    """
    if (sys.platform not in {'win32', 'linux'}
            or (manager.service.state['updates'].get('nativeUpdate') or {}).get('status') != 'waiting-for-service'):
        return
    if manager.lock.locked() or manager.closed or manager.service.closed or manager.awaiting_restart():
        return
    async with manager.lock:
        state = manager.service.state['updates']
        prior = state.get('nativeUpdate') or {}
        if sys.platform not in {'win32', 'linux'} or prior.get('status') != 'waiting-for-service':
            return
        from .release_channel_settings import selected as selected_channel
        delivery, channel = prior['delivery'], prior['channel']
        recipe = delivery['recipe']
        unavailable = {**prior, 'status': 'unavailable', 'readyToExit': False,
                       'message': 'The selected installation changed. Check for updates before continuing.'}
        if selected_channel(manager.service) != channel:
            await manager.publish(nativeUpdate=unavailable)
            return
        application = state.get('application') or {}
        if state.get('pendingApp') or state.get('appAvailable'):
            selected = state.get('pendingApp') or application
            if (selected.get('consumerBundle') or {}).get('recipe') != recipe:
                await manager.publish(nativeUpdate=unavailable)
            return
        if any(manager.running_identity.get(key) != recipe.get(key) for key in ('version', 'revision')):
            await manager.publish(nativeUpdate=unavailable)
            return
        launcher = state.get('launcherRefresh') or {}
        if launcher.get('phase') in {'failed', 'failed-unchanged', 'needs-repair'}:
            await manager.publish(nativeUpdate={**unavailable,
                'message': 'The service launcher update needs attention before the desktop can finish.'})
            return
        if launcher.get('phase') in {'waiting', 'ready', 'restarting', 'finishing', 'repairing'} or launcher.get('requested'):
            if sys.platform == 'win32' and launcher.get('phase') == 'ready':
                from .windows_launcher_follow import request_by_button
                await request_by_button(manager)  # The same saved Update covers this prerequisite.
            return
        # Recheck only the captured desktop at this operation boundary. A new
        # channel/catalog lookup, or unrelated failed component work, is not a
        # prerequisite. The preparation owner proves the exact host and files.
        shell = prior.get('shellSelection')
        native = await asyncio.to_thread(native_application, recipe, home=manager.home, shell=shell)
        if native is None or native.get('status') != 'update':
            await manager.publish(nativeUpdate={**prior,
                'status': 'current' if native and native.get('status') == 'current' else 'unavailable',
                'message': 'The desktop app is up to date.' if native and native.get('status') == 'current'
                    else 'The installed desktop app needs checking; no desktop was added or replaced.'})
            return
        if (selected_channel(manager.service) != channel or state.get('nativeUpdate') != prior
                or manager.closed or manager.service.closed or manager.awaiting_restart()):
            return
        owner = _native_setup_owner()
        result = {**prior, 'status': 'preparing',
                  'message': 'Preparing the desktop update. Amplifier and its service are still running.'}
        await manager.publish(nativeUpdate=result)
        manager.wakeup.set()  # Use the existing owner loop for this original's completion.
        try:
            prepare_kwargs = {'shell': shell} if shell is not None else {}
            prepared = await owner.prepare_native_update(
                manager.home, delivery, channel, prior['operation'], **prepare_kwargs)
            result = {**result, **{key: prepared[key] for key in
                      ('status', 'readyToExit', 'requestSha256', 'message') if key in prepared}}
        except owner.NativePreparationCancelled:
            await manager.publish(nativeUpdate={**result, 'status': 'cancelled', 'readyToExit': False,
                'message': 'Desktop preparation was cancelled. The installed app was kept.'})
            raise
        except asyncio.CancelledError:
            await manager.publish(nativeUpdate={**result, 'status': 'unknown', 'readyToExit': False,
                'message': 'Desktop preparation was interrupted. Its original request was kept.'})
            raise
        except (OSError, ValueError, RuntimeError, KeyError):
            # Inspect the same operation on the next Check; do not turn an
            # uncertain extractor into a fresh update or a host-wide failure.
            result = {**result, 'status': 'unknown', 'readyToExit': False,
                      'message': 'The desktop update has not confirmed preparation. Check its existing result before continuing.'}
        await manager.publish(nativeUpdate=result)


async def check(*, channel=None):
    """Resolve a single public channel recipe, without GitHub API or Git."""
    if review_mode.active(__version__):
        return application_state()
    from . import release_channels
    from .consumer_updates import current_delivery
    chosen = release_channels.channel(channel or release_channels.DEFAULT)
    base = {**application_state(), 'channel': chosen}
    try:
        selected = await asyncio.to_thread(release_channels.resolve, chosen)
        recipe = selected['recipe']
        installed = await asyncio.to_thread(current_delivery)
        current_recipe = installed.get('recipe') if installed else None
        comparison = release_channels.compare(recipe, version=__version__, installed_recipe=current_recipe)
        available = comparison == 'update'
        shell, shell_error = None, False
        if sys.platform in {'win32', 'linux'}:
            try:
                shell = await asyncio.to_thread(release_channels.resolve_shell, chosen)
            except (ValueError, KeyError, RuntimeError, TimeoutError, OSError):
                shell_error = True
        native = await asyncio.to_thread(native_application, recipe, shell=shell)
        if native is None and shell_error:
            native = {'id': 'native-application', 'name': 'Amplifier desktop app',
                      'status': 'unverified', 'updateAvailable': False,
                      'detail': 'Could not check desktop app updates right now. Host updates remain available.'}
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
                **({'native': native} if native is not None else {}),
                **({'shellSelection': shell} if shell is not None else {}),
                'canInstall': base['canInstall'] and launcher_ready,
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
        reason = ('invalid_response' if isinstance(error, (ValueError, KeyError)) else
                  'timeout' if isinstance(error, TimeoutError) else 'unavailable')
        detail = (
            'This installation could not read the published update channel. '
            'Repair or reinstall Amplifier to update it. No update was installed.'
            if reason == 'invalid_response' else
            'Could not check this update channel. Check the connection and try again. No update was installed.')
        return {**base, 'status': 'check_failed', 'checkStage': 'release_metadata',
                'checkReason': reason, 'detail': detail}


def _candidate_identity(release):
    return tuple(release.get(key) for key in ('attemptId', 'revision', 'generation'))


async def _stable_bootstrap(home):
    """The environment of the on-disk launcher, which app updates do not replace."""
    from .consumer_updates import running_runtime
    def packaged():
        if running_runtime(home) is None:
            return None
        from .consumer_installation import record
        return Path(record(home)['bootstrap']).resolve()
    stable = await asyncio.to_thread(packaged)
    if stable is None:
        _, _, _, installed = await installed_target()
        stable = Path(installed.get('installation') or sys.prefix).resolve()
    return stable


async def _bootstrap_can_promote(manager, bootstrap, python, validated, generation):
    """Ask the on-disk launcher to read this candidate. Selects and replaces nothing.

    False leaves a uv installation its reinstall fallback. A complete payload
    and Windows have no fallback, so a candidate they cannot select is refused.
    """
    from .application_generations import supports, can_read_candidate
    artifact, consumer = validated.get('artifact'), validated.get('consumerBundle')
    can_promote = bool(generation and supports(bootstrap))
    if can_promote and (artifact is not None or consumer is not None):
        can_promote = await manager.diagnostics.run('bootstrap-artifact-compatibility',
            can_read_candidate, process, bootstrap, python, validated, home=manager.home)
    if consumer is not None and not can_promote:
        error = ValueError('This launcher cannot select a complete payload; update its native installer first.')
        error.diagnostic_facts = {'reason': 'native-installer-required'}
        raise error
    if sys.platform == 'win32' and (not can_promote or (artifact is None and consumer is None)):
        raise ValueError('Windows updates require an official qualified immutable app generation; '
                         'the current installation was not replaced.')
    return can_promote


async def _require_launcher_reads(manager, candidate, record):
    """Refuse a payload that the on-disk launcher cannot read before it is offered.

    "Waiting for work" promises an install (#3230). True means that the launcher
    read this payload. False means that it was not asked here.
    """
    from .consumer_updates import running_runtime
    packaged = await asyncio.to_thread(running_runtime, manager.home) is not None
    if not packaged and (record.get('consumerBundle') or {}).get('kind') != 'composed':
        return False  # Staging needs no uv discovery; activation must still ask.
    try:
        bootstrap = await _stable_bootstrap(manager.home)
    except (OSError, RuntimeError, ValueError):
        if packaged:
            raise
        return False  # Nothing was verified; activation must still ask.
    return await _bootstrap_can_promote(manager, bootstrap, candidate['prefix'],
                                        record, record['generation'])


def _require_channel(manager, release):
    from .release_channel_settings import selected
    # A prepared historical receipt keeps its original protocol. New recipe
    # candidates bind the captured preference across every qualification await.
    if release.get('releaseRecipe') is not None and release.get('channel') != selected(manager.service):
        raise ValueError('The update channel changed. Check for updates again.')


COMPOSED_BOOTSTRAP_WAIT = (
    'This installation needs a launcher update. Run the installer again; your chats will be kept.')


async def _composed_bootstrap_ready(home=None):
    """A selected generation is an ordinary installed application.

    Check the installation's bootstrap binding here. Activation separately runs
    the actual bootstrap reader against the exact candidate before selection;
    a version difference alone never requires copying the app into its launcher.
    """
    from .application_generations import active, bootstrap_identity, supports
    from .host.config import app_home
    home = app_home() if home is None else home
    selected = await asyncio.to_thread(active, home)
    stable = await _stable_bootstrap(home)
    def check_binding():
        prefix = Path(sys.prefix).resolve()
        if not Path(__file__).resolve().is_relative_to(prefix) or not supports(stable):
            return False
        if selected is None:
            return prefix == stable
        return (prefix == selected['prefix'].resolve()
                and selected['bootstrap'] == bootstrap_identity(stable))
    return await asyncio.to_thread(check_binding)


async def _require_composed_bootstrap(release, home):
    if ((release.get('consumerBundle') or {}).get('kind') == 'composed'
            and not await _composed_bootstrap_ready(home)):
        raise ValueError(COMPOSED_BOOTSTRAP_WAIT)


async def stage(manager, *, feature=None, request_id=None):
    review_mode.require_public_host(__version__)
    from .safe_update import idle_wait
    state = manager.service.state['updates']
    drain = state.get('drain') or {}
    # Capture any active idle-wait request before the first await so a Cancel
    # arriving during preflight (e.g., installed_extras) is still carried onto
    # the newly staged candidate.
    manager._stage_wait_request_id = (
        drain['waitForIdle']['requestId']
        if idle_wait(state) and isinstance(drain.get('waitForIdle'), dict)
        else None)
    try:
        from .app_features import selection
        if feature:
            # Warm the _observed_runtime cache off-loop before synchronous selection() reads it.
            from .consumer_updates import running_runtime
            await asyncio.to_thread(running_runtime, manager.home)
        selected = selection(manager, feature, request_id) if feature else None
        revision = selected['hostApp']['revision'] if selected else manager.service.state['updates'].get('application',{}).get('revision')
        expected_version = selected['hostApp']['version'] if selected else manager.service.state['updates'].get('application',{}).get('latest')
        expected_version = (expected_version.removeprefix('v')
                            if isinstance(expected_version, str) and version_tuple(expected_version) else None)
        extras = validated_extras(selected['extras'] if selected else await asyncio.to_thread(installed_extras))
        manager.diagnostics.begin('application',revision,application_extras=extras,expected_version=expected_version)
        manager.diagnostics.record('stage','started')
        try:await _stage(manager, selected=selected, extras=extras)
        except asyncio.CancelledError:raise
        except Exception as error:
            phase=manager.diagnostics.state.get('latest',{}).get('phase','stage')
            reason=getattr(error,'diagnostic_facts',{}).get('reason')
            if manager.diagnostics.state.get('latest',{}).get('status')!='failed':manager.diagnostics.record(phase,'failed',errorType='ValueError',reason=reason)
            from .safe_update import release_idle_wait
            release_idle_wait(manager.service.state['updates'], result='failed')
            from .update_command_details import guidance
            from .update_diagnostics import failure_guidance
            await manager.publish(phase='error',error=failure_guidance({'reason':reason}) if reason=='native-installer-required' else
                                  'Application update failed during '+phase.replace('-',' ')+'. The running host was retained.'+
                                  guidance(manager.diagnostics.state.get('lastFailure', {})))
            raise
    finally:
        manager._stage_wait_request_id = None


async def _stage(manager, *, selected=None, extras):
    review_mode.require_public_host(__version__)
    release=({'status':'update','revision':selected['hostApp']['revision'],
              'latest':selected['hostApp']['version'],'featureSelection':selected}
             if selected else manager.service.state['updates'].get('application',{}))
    if release.get('canInstall') is False:
        if release.get('waitingForSettlement'):
            raise ValueError(COMPOSED_BOOTSTRAP_WAIT)
        raise ValueError('This development preview is managed by its owner. Update its checkout and restart it to install a new app version.')
    if release.get('status')!='update':raise ValueError('Check for an application release first')
    artifacts.stable_version(release.get('latest'))
    _require_channel(manager, release)
    revision=release['revision']
    if not re.fullmatch('[0-9a-f]{40}',revision):raise ValueError('Invalid release revision')
    from .consumer_updates import running_runtime
    packaged = await asyncio.to_thread(running_runtime, manager.home)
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
    host_graph=await manager.diagnostics.run('host-components',asyncio.to_thread,components.installed_graph)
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
    output=await manager.diagnostics.run('candidate-probe',process,python,'-B','-I','-c',PROBE,*extras,timeout=30)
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
        await manager.diagnostics.run('candidate-dependencies',process,python,'-B','-I','-c',DEPENDENCY_PROBE,*extras,timeout=30)
    manager.diagnostics.sync('candidate-components-record',write_private,folder/'components.txt',components.requirements(graph))
    artifact_proof = {}
    if artifact is not None:
        from .application_generations import bootstrap_identity
        artifact_proof = {'artifact': artifact, 'installation': bootstrap_identity(python.parent.parent)}
    manager.diagnostics.sync('candidate-record',write_private,folder/'validated.json',json.dumps({'revision':revision,'version':installed,'hostVersion':__version__,'attemptId':manager.diagnostics.state['attemptId'],'extras':extras,'generation':generation,'componentGraph':graph,'componentDigest':components.digest(graph),'hostGraph':host_graph,'hostDigest':components.digest(host_graph),**artifact_proof,**({'featureSelection':selected} if selected else {})}))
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
    review_mode.require_public_host(__version__)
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
    host_graph = await manager.diagnostics.run('host-components', asyncio.to_thread, components.installed_graph)
    total_bytes = None
    if selection.get('kind') == 'composed':
        from . import release_channels
        total_bytes = sum(selection['recipe'][name]['size'] for name in release_channels.FILES)
    initial_progress = {
        'stage': 'downloading',
        'version': version,
        'bytesDownloaded': 0,
        'totalBytes': total_bytes,
        'percent': 0 if total_bytes else None,
    }
    await manager.publish(phase='staging', detail=f'Downloading Amplifier v{version}…',
                          error=None, downloadProgress=initial_progress)
    loop = asyncio.get_running_loop()
    progress_closed = False
    latest_payload = None
    progress_task = None
    last_published_at = time.monotonic()
    last_percent = 0 if total_bytes else None
    last_bytes = 0
    min_interval = 1.0
    indeterminate_step = 16 * 1024 * 1024

    async def _drain_progress():
        nonlocal latest_payload
        while latest_payload is not None and not progress_closed:
            payload = latest_payload
            latest_payload = None
            try:
                async with manager.service.lock:
                    if progress_closed or manager.service.state['updates'].get('phase') != 'staging':
                        return
                    manager.service.state['updates']['downloadProgress'] = payload
                    manager.service._publish_progress(
                        session_ids=set(), record_only=True, global_keys={'updates'})
            except Exception:
                return

    def _schedule_progress(payload):
        nonlocal latest_payload, progress_task
        if progress_closed:
            return
        latest_payload = payload
        if progress_task is None or progress_task.done():
            progress_task = loop.create_task(_drain_progress())

    def _on_download_progress(downloaded, total):
        nonlocal last_published_at, last_percent, last_bytes
        if progress_closed:
            return
        now = time.monotonic()
        if isinstance(total, int) and total > 0:
            clamped = max(0, min(int(downloaded), total))
            percent = max(0, min(100, (clamped * 100) // total))
            done = clamped >= total
            if not done and (percent == last_percent or now - last_published_at < min_interval):
                return
            last_percent = percent
            last_bytes = clamped
            last_published_at = now
            payload = {
                'stage': 'downloading',
                'version': version,
                'bytesDownloaded': clamped,
                'totalBytes': total,
                'percent': percent,
            }
        else:
            clamped = max(0, int(downloaded))
            if clamped - last_bytes < indeterminate_step or now - last_published_at < min_interval:
                return
            last_bytes = clamped
            last_published_at = now
            payload = {
                'stage': 'downloading',
                'version': version,
                'bytesDownloaded': clamped,
                'totalBytes': None,
                'percent': None,
            }
        try:
            loop.call_soon_threadsafe(_schedule_progress, payload)
        except Exception:
            pass

    try:
        archive = await manager.diagnostics.run('candidate-artifact', consumer_updates.download,
            download_folder, selection, version=version, target=selection['target'],
            home=manager.home, on_progress=_on_download_progress)
    finally:
        progress_closed = True
    await manager.publish(phase='validating', detail=f'Unpacking and verifying Amplifier v{version}…',
                          downloadProgress=None)
    candidate = await manager.diagnostics.run('candidate-probe', consumer_updates.stage_candidate,
        manager.home, archive, delivery=selection, revision=release['revision'], version=version,
        target=selection['target'], generation=generation, publish_receipt=False)
    def verify_capabilities():
        if candidate['extras'] != extras:
            raise ValueError('This complete payload does not preserve the installed optional capabilities; the current app is kept.')
    manager.diagnostics.sync('candidate-capabilities', verify_capabilities)
    record = {key: value for key, value in candidate.items() if key not in {'folder', 'prefix'}}
    record.update(hostVersion=__version__, attemptId=manager.diagnostics.state['attemptId'],
                  hostGraph=host_graph, hostDigest=components.digest(host_graph))
    manager.diagnostics.sync('candidate-record', write_private, folder/'validated.json', json.dumps(record))
    _require_channel(manager, release)
    await _require_composed_bootstrap(release, manager.home)
    launcher_read = await _require_launcher_reads(manager, candidate, record)
    manager.diagnostics.clear_failure()
    manager.diagnostics.record('stage', 'succeeded', observedVersion=version)
    intent = manager.service.state['updates'].get('applicationIntent')
    staged = {**release, 'attemptId': record['attemptId'], 'generation': generation, 'extras': extras,
        **({'updateIntent': copy.deepcopy(intent)} if intent is not None else {})}
    if launcher_read:
        manager._bootstrap_read = _candidate_identity(staged)
    await _publish_staged(manager, staged)


async def _publish_staged(manager, release):
    from .update_health import PREPARED_WAITING
    await manager.publish(phase='app-staged', pendingApp=release, detail=PREPARED_WAITING)


async def activate(manager, *, force=None):
    review_mode.require_public_host(__version__)
    async with manager.service.runtime_lifecycle():
        await _activate_serialized(manager, force=force)


async def _activate_serialized(manager, *, force=None):
    review_mode.require_public_host(__version__)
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
            from .safe_update import cancelled_for_candidate, waiting
            if force is None and cancelled_for_candidate(pending):
                return
            pinned = waiting(state)
            if force is None and not pinned and supersedes_staged(state.get('application', {}), pending):
                # A check may finish while activation waits for the runtime owner.
                # Let the existing install intent qualify that newer target first.
                # Explicit force confirmation remains bound to its exact candidate.
                manager.wakeup.set()
                return
            selected = pending.get('featureSelection')
            try:
                try:
                    await _activate(manager, force=force)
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
                from .update_diagnostics import exception_facts, failure_guidance
                last=manager.diagnostics.state.get('latest',{})
                if last.get('status')!='failed':
                    manager.diagnostics.begin('application',pending.get('revision'),application_extras=pending.get('extras'))
                    manager.diagnostics.record('activation-validation','failed',**exception_facts(error))
                state=manager.service.state['updates']
                if isinstance(state.get('pendingApp'),dict) and state['pendingApp'].get('generation') and state.get('phase')!='activating':
                    # Preserve the failed generation as evidence, but allow a later
                    # explicit Install to create a new candidate. Never retry effects.
                    reason=exception_facts(error).get('reason')
                    await manager.publish(phase='error',pendingApp=None,appAvailable=state.get('application',{}).get('status')=='update' if selected else True,
                        error=failure_guidance({'reason':reason}) if reason=='native-installer-required' else
                            'The staged application changed or could not be validated. Install again to prepare a new candidate.',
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
            error = ValueError('The serving payload differs from the installer launch target')
            error.diagnostic_facts = {'reason': 'launcher-mismatch'}
            raise error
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
    if not uv:
        raise ValueError('Install and launch this app with uv tool before applying application updates')
    env=git_environment()
    tool_root=Path(await process(uv,'tool','dir',env=env,timeout=10)).expanduser()
    bin_root=Path(await process(uv,'tool','dir','--bin',env=env,timeout=10)).expanduser()
    # Retain lexical Windows components for the native reparse/ACL boundary.
    if os.name!='nt':
        tool_root,bin_root=tool_root.resolve(),bin_root.resolve()
    prefix=tool_root/'amplifier-unified'
    folder, suffix = ('Scripts', '.exe') if os.name == 'nt' else ('bin', '')
    # The installation owns its absolute entry. Another product earlier on PATH
    # neither selects this update target nor blocks the existing installation.
    # An old bootstrap keeps its original entry until explicit reinstall.
    name = 'amplifier' if (prefix / folder / ('amplifier' + suffix)).is_file() else 'amplifier-unified'
    launcher = prefix / folder / (name + suffix)
    public_launcher = bin_root / (name + suffix)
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
        validate_launcher(prefix,bin_root,str(public_launcher))
    elif not launcher.is_file() or public_launcher.resolve()!=launcher.resolve():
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

async def _activate(manager, *, force=None):
    review_mode.require_public_host(__version__)
    release=manager.service.state['updates'].get('pendingApp')
    if not release:return
    try:
        artifacts.stable_version(release.get('latest'))
    except ValueError:
        raise ValueError('App release must pass stable-version validation before activation') from None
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
    artifacts.stable_version(validated.get('version'))
    from . import consumer_updates
    consumer = (await consumer_updates._preparation_file_work(consumer_updates.selected_runtime, folder, validated)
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
            extras_match=extras==await asyncio.to_thread(installed_extras)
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
        current_host_graph = await asyncio.to_thread(components.installed_graph)
        if components.digest(host_graph)!=validated.get('hostDigest') or current_host_graph!=host_graph:
            raise ValueError('The installed host components changed after validation; prepare a new candidate')
        if (folder/'components.txt').read_text()!=components.requirements(graph):
            raise ValueError('The component resolution changed after validation')
        if selected:
            from .app_features import require_preserved_components
            require_preserved_components(graph, host_graph)
    helper_python=(consumer.python if consumer is not None else
        marker.parent/'tools/amplifier-unified'/('Scripts/python.exe' if os.name=='nt' else 'bin/python'))
    if force is None:
        # Active work is about to be waited for: refuse first what this launcher
        # cannot select (#3230). The check after the wait stays authoritative,
        # so one proof per candidate is enough here.
        if (consumer is not None and manager.app_busy()
                and getattr(manager, '_bootstrap_read', None) != _candidate_identity(release)):
            manager.diagnostics.begin('application',revision,validated.get('attemptId') or release.get('attemptId'),
                                      application_extras=release.get('extras'))
            if await _bootstrap_can_promote(manager, await _stable_bootstrap(manager.home),
                                            helper_python, validated, generation):
                manager._bootstrap_read = _candidate_identity(release)
        from .update_drain import prepare
        if not await prepare(manager, release):
            return
    manager.diagnostics.begin('application',revision,validated.get('attemptId') or release.get('attemptId'),
                              application_extras=validated.get('extras'))
    uv,executable,installed_python,previous=await manager.diagnostics.run('target-discovery',installed_target)
    from .update_readiness import artifact_context
    previous_artifact = artifact_context(manager)
    if previous_artifact is not None:
        previous['artifact'] = previous_artifact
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
    from .application_generations import active
    bootstrap = Path(previous['installation']) if previous.get('installation') else Path(sys.prefix)
    can_promote = await _bootstrap_can_promote(manager, bootstrap, helper_python, validated, generation)
    if force is not None:
        if not can_promote:
            raise ValueError('Force restart requires a qualified immutable application generation. Wait for work to finish on this installation.')
    if artifact is not None and not can_promote:
        # A fallback reinstallation consumes bytes again. Recheck before the
        # durable replacement fence or any interruption of the serving host.
        await manager.diagnostics.run('replacement-artifact', asyncio.to_thread,
            artifacts.verify, artifact, validated['version'], revision)
    selection_before = active(manager.home) if can_promote else None
    bootstrap_before = None
    if can_promote:
        from .application_generations import bootstrap_identity
        bootstrap_before = bootstrap_identity(bootstrap)
    recovery = None
    if can_promote and force is None and sys.platform == 'win32':
        # Capture the serving graph and launch pointer BEFORE changing either.
        # In-place reinstalls have no untouched old environment to restore.
        from .app_features import running_application
        from .application_generations import bootstrap_identity
        try:
            old_pointer = active(manager.home)
            previous_runtime = await asyncio.to_thread(consumer_updates.running_runtime, manager.home)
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
                recovery['consumerBundle'] = await asyncio.to_thread(consumer_updates.current_delivery, manager.home)
                recovery['consumerFolder'] = str(previous_runtime.folder)
        except (OSError, ValueError, metadata.PackageNotFoundError) as error:
            raise ValueError('Windows activation requires a verified untouched previous installation for recovery; '
                             'the running host and launch target were not changed.') from error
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
    expected_replacement = copy.deepcopy(replacement)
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
        if sys.platform == 'win32' or not can_promote:
            manager.diagnostics.sync('recovery-record',write_private,manager.directory/'previous-app.json',json.dumps(previous))
        resolution_args=['--overrides',str(folder/'components.txt'),
                         '--with-requirements',str(folder/'components.txt')] if graph is not None else []
        from .application_generations import promote
        # POSIX verifies the unchanged candidate before the sole atomic selection.
        # Windows retains its separately qualified replacement/recovery protocol.
        if can_promote:
            target = {'folder': folder, 'prefix': helper_python.parent.parent}
            if sys.platform == 'win32':
                target = manager.diagnostics.sync('replacement-promote', promote, manager.home,
                    validated, bootstrap, retain_previous=True)
                promoted = target
            from .application_generations import executable as generation_executable
            from .consumer_setup_operations import _settled_thread
            # A complete payload read must not block health/Cancel or outlive
            # the replacement owner when it is cancelled.
            installed_python = await manager.diagnostics.run('replacement-executable',
                _settled_thread, generation_executable, target)
            async with manager.service.lock:
                state = manager.service.state['updates']
                if (state.get('pendingReplacement') != expected_replacement
                        or state.get('pendingRestart')
                        or active(manager.home) != (target if promoted is not None else selection_before)):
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
        if can_promote and sys.platform != 'win32':
            async with manager.service.lock:
                state = manager.service.state['updates']
                if (state.get('pendingReplacement') != expected_replacement or state.get('pendingRestart')
                        or active(manager.home) != selection_before
                        or bootstrap_identity(bootstrap) != bootstrap_before):
                    raise ValueError('The application selection changed before activation')
                promoted = manager.diagnostics.sync('replacement-promote', promote,
                    manager.home, validated, bootstrap)
    except asyncio.CancelledError:
        if (can_promote and sys.platform != 'win32' and force is None
                and await _keep_unselected_application(manager, expected_replacement, selection_before)):
            if selected:
                await record(manager, selected['requestId'], 'interrupted',
                    detail='Candidate verification was interrupted. The current application was unchanged.')
            raise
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
        if (can_promote and sys.platform != 'win32' and force is None
                and await _keep_unselected_application(manager, expected_replacement, selection_before)):
            if selected:
                await record(manager, selected['requestId'], 'error',
                    detail='The candidate could not be verified. The current application was unchanged.')
            return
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
        await manager.diagnostics.run('restart-helper',asyncio.create_subprocess_exec,str(helper_python),'-B',str(helper),str(os.getpid()),json.dumps(options),str(manager.directory/'restart.log'),start_new_session=True,stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL,env=worker_environment())
    except (OSError,ValueError):
        await manager.publish(phase='activating',error='The update installed, but its restart helper could not start. Restart Amplifier from the terminal.',
                              detail='Waiting for a healthy restarted host. New work remains paused.')
        return
    import signal
    manager.diagnostics.record('restart-request','succeeded')
    os.kill(os.getpid(),signal.SIGTERM)


async def _keep_unselected_application(manager, replacement, selection_before):
    """A failed candidate check before selection leaves this host untouched.

    This does not restore an earlier version. Any changed pointer or unconfirmed
    publication keeps the existing interrupted-operation fence for recovery.
    """
    from .application_generations import active
    async with manager.service.lock:
        state = manager.service.state['updates']
        if (state.get('pendingReplacement') != replacement or state.get('pendingRestart')
                or manager.running_identity['instanceId'] != replacement['sourceInstanceId']
                or active(manager.home) != selection_before):
            return False
        before = copy.deepcopy(state)
        state.update(phase='error', pendingApp=None, pendingReplacement=None, appAvailable=True,
            error='The update could not be verified. Amplifier is still running the unchanged application.',
            detail='No application was replaced. You can keep working and try the update again.')
        try:
            manager._derive_state()
            manager.service._publish_changes(globals={'updates'})
        except BaseException:
            state.clear()
            state.update(before)
            raise
        manager.wakeup.set()
        return True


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
        previous_runtime = await asyncio.to_thread(running_runtime, manager.home)
        if (previous_runtime is None or str(previous_runtime.folder) != recovery.get('consumerFolder')
                or await asyncio.to_thread(current_delivery, manager.home) != recovery['consumerBundle']):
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


async def verify_uv_settlement(manager, target):
    """Read an unfinished legacy UV settlement; never start another one."""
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
            error=('The app installed, but the managed restart request was rejected. Run amplifier service restart.' if rejected else None),
            detail=('Waiting for a healthy restarted host. New work remains paused.' if rejected else
                    'Restart request confirmation was interrupted. Waiting for a healthy restarted host; new work remains paused. If it does not reconnect, run amplifier service restart.'))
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
    for proxy in config['trusted_proxies']:options.extend(['--trusted-proxy',proxy])
    if config['tls']['method']!='none':
        for field in ('cert','key'):
            if config['tls'][field]:options.extend(['--tls-'+field,config['tls'][field]])
    return options
