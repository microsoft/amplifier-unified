"""Native Windows lifecycle behind the shared online setup entry.

Release choice and composition have already finished. This adapter binds those
bytes to the existing private receipt, adoption, maintenance and service owners.
It never changes package indexes, certificate policy or conversation state.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

from . import windows_consumer_payload as payload, windows_consumer_paths as paths
from . import windows_consumer_adoption as adoption, windows_consumer_upgrade as upgrade
from . import windows_uninstall as uninstall

ROOT_DIRS = ('app', 'shared', 'ownership', 'capture', 'import', 's', 'workspace',
             'cache', 'python', 'python-bin', 'tools', 'tool-bin', 'temp')


def _raw(root, name):
    try:
        return paths.raw(root, name)
    except FileNotFoundError:
        return None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def _write(root, name, value, *, previous=None):
    upgrade._set(root, name, previous, _json(value))


def _started(root):
    raw = _raw(root, uninstall.STARTED)
    if raw is None:
        return None
    value = json.loads(raw)
    if (value.get('kind') != 'online-setup' or value.get('schema') != 1
            or value.get('root') != str(root) or not re.fullmatch('[a-f0-9]{32}', value.get('id', ''))):
        raise ValueError('An earlier setup is unfinished. Keep its files and check its saved result.')
    return value


def _result(root, status, message, **extra):
    return {'schemaVersion': 1, 'ok': status != 'failed', 'status': status,
            'message': message, 'root': str(root), **extra}


def setup_channel(home):
    """Consume only the completed setup choice for this exact installed code."""
    from . import application_generations as generations, release_channels
    home = Path(home)
    if not os.path.lexists(home / paths.BINDING) and (
            home.name != 'app' or not os.path.lexists(home.parent / uninstall.COMPLETE)):
        return None  # Ordinary script/CLI installs have no setup channel receipt.
    root = paths.from_home(home)
    raw = _raw(root, uninstall.COMPLETE)
    if raw is None:
        return None
    complete = json.loads(raw)
    if 'releaseChannel' not in complete and 'channelSetupOperation' not in complete:
        return None
    current = payload.record(home)
    active = generations.active(home)
    if active is not None:
        # A later in-app update must not reapply a setup choice for old code.
        current = active
    if (complete.get('schema') != 1 or complete.get('packaged') is not True
            or complete.get('version') != current['version'] or complete.get('revision') != current['revision']):
        return None
    operation = complete.get('channelSetupOperation')
    if not isinstance(operation, str) or not re.fullmatch('[a-f0-9]{32}', operation):
        raise ValueError('The setup channel operation is invalid.')
    return {'channel': release_channels.channel(complete['releaseChannel']), 'operation': operation,
            'version': current['version'], 'revision': current['revision']}


def discover(destination):
    from .windows_files import address
    from . import windows_service as service
    from .release_channel_settings import read_saved
    root = address(destination)
    if os.path.lexists(root):
        if uninstall.unfinished(root):
            return _result(root, 'waiting', 'Finish the existing uninstall before running setup.', kind='blocked')
        started = _started(root)
        if started:
            return _result(root, 'unknown', 'Setup was interrupted. Check its saved operation before another attempt.',
                           kind='consumer', operation={'id': started['id'], 'root': str(root)})
    observed, spec = service._read()
    if spec is not None:
        home = Path(spec.data_dir)
        try:
            owner = paths.from_home(home)
            saved = json.loads(paths.raw(owner, payload.RECEIPT))
        except FileNotFoundError:
            owner, saved = None, None
        except ValueError:
            # A script without a packaged binding is checked by its own owner.
            if os.path.lexists(home / paths.BINDING):
                raise
            owner, saved = None, None
        if saved is not None and saved.get('kind') == payload.KIND:
            if owner != root and _started(owner):
                pending = _started(owner)
                return _result(owner, 'unknown', 'An earlier setup needs its saved result checked.',
                               kind='consumer', operation={'id': pending['id'], 'root': str(owner)})
            current = payload.record(home)
            if payload.bootstrap(spec.python, home) != Path(current['bootstrap']):
                raise ValueError('The saved task and packaged installation differ.')
            return _result(owner, 'installed', 'Amplifier setup can update or repair this installation.',
                           kind='consumer', home=str(home), selection=None, operation=None,
                           channel=read_saved(home) or 'recommended')
        if saved is not None and saved.get('kind') == 'windows-consumer-preview':
            files = {name: upgrade._read(owner, name) for name in upgrade.FILES}
            upgrade._legacy(owner, files)
            return _result(owner, 'installed', 'Amplifier setup can keep this installation and its chats.',
                           kind='legacy', home=str(home), selection=None, operation=None,
                           channel=read_saved(home) or 'recommended')
        selected = adoption._selection(root, allow_running=True)
        return _result(root, 'available', 'Setup will keep your chats in their existing folders.',
                       kind='script', selection=selected, operation=None, home=str(home),
                       channel=read_saved(home) or 'recommended')
    receipt = _raw(root, payload.RECEIPT) if root.exists() else None
    if receipt:
        saved = payload.read(root)
        payload.qualification(root, saved)
        home = paths.home(root)
        return _result(root, 'installed', 'Amplifier is installed and has no registered background task.',
                       kind='consumer', selection=None, operation=None, home=str(home),
                       channel=read_saved(home) or 'recommended')
    if root.exists() and any(root.iterdir()):
        return _result(root, 'waiting', 'Choose an empty setup folder or the existing Amplifier installation.', kind='blocked')
    return _result(root, 'available', 'Amplifier is ready to install.', kind='fresh', selection=None,
                   operation=None, channel='recommended')


def _verified(value):
    from .consumer_bundles import validate_bundle
    from .consumer_updates import validate_delivery
    from .release_channels import channel
    channel(value['channel'])
    target = payload.target()
    delivery = validate_delivery(value['delivery'], version=value['version'], target=target)
    if value['target'] != target:
        raise ValueError('Use the Windows setup for this computer’s architecture.')
    folder = Path(value['payload'])
    manifest = validate_bundle(folder, expected_sha256=delivery['manifestSha256'], target=target)
    if manifest['version'] != value['version'] or manifest['source'] != value['revision']:
        raise ValueError('The selected Windows payload identity changed.')
    if Path(sys.prefix) != folder / 'python' or not Path(__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise ValueError('Run the verified online setup package, not a source checkout.')
    return folder, delivery, manifest


def _not_older(found, delivery):
    """Recheck saved installation order under Setup's existing exclusion."""
    if found['kind'] == 'fresh':
        return
    from . import application_generations as generations, release_channels
    from .windows_launcher_refresh import launcher_facts
    home = Path(found['home'])
    # The pointer and its qualification identify the selected version. Repair
    # replaces it with independently verified bytes; damaged old code need not
    # be executable merely to establish ordering.
    current = generations.active(home)
    if current is None and found['kind'] == 'consumer':
        current = payload.record(home)
    elif current is None and found['kind'] == 'script':
        binding = found['selection']['bootstrap']
        current = launcher_facts(binding['prefix'])
        if current['identity'] != binding:
            raise ValueError('The original application changed while setup was preparing.')
    elif current is None:
        root = Path(found['root'])
        current, _ = upgrade._legacy(root, {name: upgrade._read(root, name) for name in upgrade.FILES})
    installed = current.get('consumerBundle') or current.get('delivery') or {}
    recipe = delivery['recipe']
    if release_channels.compare(recipe, version=current['version'],
            installed_recipe=installed.get('recipe')) == 'ahead':
        raise ValueError('This installation is newer than the selected channel. Its files were kept.')


def _helpers(root, source, manifest):
    """Copy only helper members already covered by the complete payload hash."""
    from .windows_files import directory
    expected = {'uv/uv.exe', 'git/cmd/git.exe', 'amplifier-unified.exe'}
    rows = [entry for entry in manifest['files'] if entry['path'].startswith('setup/windows/')]
    relative_names = {entry['path'].removeprefix('setup/windows/') for entry in rows}
    if not expected <= relative_names:
        raise ValueError('The selected runtime has no complete Windows setup tools.')
    for entry in rows:
        relative = entry['path'].removeprefix('setup/windows/')
        if relative == 'amplifier-unified.exe':
            relative = 'bin/amplifier-unified.exe'
        elif not relative.startswith(('uv/', 'git/')):
            raise ValueError('The runtime contains an unknown setup tool.')
        target = root / relative
        with directory(target.parent, owned_root=root, create=True) as owned:
            if relative == 'bin/amplifier-unified.exe':
                with (source / entry['path']).open('rb') as incoming:
                    raw = incoming.read(payload.MAX_LAUNCHER_BYTES + 1)
                if (len(raw) > payload.MAX_LAUNCHER_BYTES or len(raw) != entry['size']
                        or hashlib.sha256(raw).hexdigest() != entry['sha256']):
                    raise ValueError('The Windows command launcher changed or exceeds its private-file limit.')
                # Its reader requires TokenUser ownership. An elevated caller's
                # default owner can instead be Administrators, even below a
                # private directory. Keep creation with the private-file owner.
                owned.publish_private(target.name, raw)
                continue
            with (source / entry['path']).open('rb') as incoming, target.open('xb') as outgoing:
                shutil.copyfileobj(incoming, outgoing, 1 << 20)
            with target.open('rb') as copied:
                if hashlib.file_digest(copied, 'sha256').hexdigest() != entry['sha256']:
                    raise ValueError('A Windows setup tool changed during copying.')


def _initial(root, source, delivery, manifest, value):
    from .windows_files import directory
    from .consumer_bundles import stage_bundle
    with directory(root, owned_root=root, create=False):
        for name in ROOT_DIRS:
            with directory(root / name, owned_root=root, create=True):
                pass
        stage_bundle(source, root / 'host', expected_sha256=delivery['manifestSha256'], target=delivery['target'])
        _helpers(root, source, manifest)
        launcher = (root / 'bin/amplifier-unified.exe').read_bytes()
        receipt = {'schema': 2, 'kind': payload.KIND, 'version': value['version'], 'revision': value['revision'],
                   'delivery': delivery, 'launcherSha256': hashlib.sha256(launcher).hexdigest(),
                   'uv': str(root / 'uv/uv.exe'), 'git': str(root / 'git/cmd/git.exe')}
        _write(root, payload.RECEIPT, receipt)


async def _child(root, python, request, phase):
    from .windows_files import directory
    name = 'online-' + request['operation'] + '-' + phase + '.json'
    with directory(root / 'temp', owned_root=root, create=True) as owned:
        raw = _json({**request, 'phase': phase})
        owned.publish_private(name, raw)
    command = [str(python), '-I', '-B', '-m', 'amplifier_web.consumer_online_windows',
               '--request', str(root / 'temp' / name)]
    result = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True,
        timeout=1800, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'UV_NO_INDEX': '1', 'PIP_NO_INDEX': '1'})
    if len(result.stdout) > 128 * 1024:
        raise ValueError('Setup returned an invalid result. Its saved operation was retained.')
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get('schemaVersion') != 1:
        raise ValueError('Setup returned no confirmed result. Its saved operation was retained.')
    if result.returncode or response.get('ok') is False:
        return response
    with directory(root / 'temp', owned_root=root, create=False) as owned:
        owned.remove_private(name, hashlib.sha256(raw).hexdigest())
    return response


def _complete(request):
    return {'schema': 1, 'version': request['version'], 'revision': request['revision'], 'packaged': True,
            'releaseChannel': request['channel'], 'channelSetupOperation': request['operation']}


def _selected(root, request):
    current = payload.record(paths.home(root))
    if any(current[name] != request[name] for name in ('version', 'revision', 'delivery')):
        raise ValueError('The installed payload differs from the saved setup selection.')
    return current


def _finish_entries(root, request):
    """The same confirmed shell finish for a repair and its explicit continuation."""
    from .windows_consumer import _one_at_a_time, integrate
    from . import windows_consumer_shell as shell
    home = paths.home(root)
    with _one_at_a_time(root):
        current = _selected(root, request)
        complete = _complete(request)
        previous = _raw(root, uninstall.COMPLETE)
        if previous is None or json.loads(previous) != complete:
            _write(root, uninstall.COMPLETE, complete, previous=previous)
        if request['kind'] == 'consumer':
            return shell.preserve(root, current['version'], home=home)
        return integrate(root)


async def _finish(root, request, *, fresh):
    from .windows_consumer import audit, launch
    if fresh:
        await asyncio.to_thread(audit, root)
        if request['kind'] == 'script':
            result = await adoption._native_setup(root)
            if result.get('committed') is not True:
                return _result(root, 'unknown', 'Setup could not confirm the preserved installation.', operation=result.get('operation'))
    await asyncio.to_thread(_finish_entries, root, request)
    if request.get('startup', True):
        result = await launch(root, open_browser=not request.get('noOpen'))
        observed = await payload.observe_installed(root)
        if (observed.get('ok') is not True or
                not request.get('noOpen') and result.get('browser', {}).get('opened') is not True):
            return _result(root, 'waiting', 'Amplifier is installed. Finish its normal start or certificate question.',
                           home=str(paths.home(root)), installationComplete=True)
        return _result(root, 'ready', 'Amplifier is ready.', home=str(paths.home(root)), installationComplete=True)
    return _result(root, 'installed', 'Amplifier is installed and remains stopped.',
                   home=str(paths.home(root)), installationComplete=True)


def _cleanup_maintenance(root):
    """Remove only the settled staging names through their existing owner."""
    from contextlib import ExitStack
    from . import windows_files as files, windows_removal as removal, windows_launcher_refresh as refresh
    from .windows_consumer import _one_at_a_time
    home = paths.home(root)
    with _one_at_a_time(root), refresh._lock(home), ExitStack() as pins:
        owner = refresh.TaskService(home)
        if owner.handoff_in_flight() or uninstall.unfinished(root):
            raise ValueError('Another installation operation is still finishing.')
        payload.qualification(root)
        services = pins.enter_context(files.directory(home / 'config/services', owned_root=home))
        raw = services.read_private(refresh.JOURNAL, limit=1024 * 1024)
        journal = json.loads(raw)
        selection = paths.raw(root, 'new.json')
        selection_hash = hashlib.sha256(selection).hexdigest()
        setup = {'root': str(root), 'selection': str(root / 'new.json'), 'payload': str(root / 'new'),
                 'selectionSha256': selection_hash}
        if (journal.get('done') is not True or journal.get('result') != 'refreshed'
                or journal.get('setup') != setup or journal.get('registration') != owner.registration):
            raise ValueError('The saved repair has no confirmed completion. Keep its staging files.')
        upgrade._maintenance_journal(root, setup, journal)
        # The completed operation already offers the superseded launcher to
        # the existing cleanup owner. No personal directory is a staging name.
        if journal.get('setupBaseline') is not None:
            refresh._retain_for_cleanup(home, Path(journal['previous']), proof=journal['setupBaseline'])
        root_pin = pins.enter_context(files.directory(root, owned_root=root))
        delete_selection = pins.enter_context(root_pin.removal_private('new.json', selection_hash))
        delete_journal = pins.enter_context(services.removal_private(refresh.JOURNAL, hashlib.sha256(raw).hexdigest()))
        with removal.folder(root) as folder:
            result = folder.remove(['new'])
            if result['leftCount'] or 'new' in folder.names():
                raise ValueError('The completed repair files are still in use. Keep its saved result.')
        delete_selection()
        delete_journal()


async def _effect(request):
    from .windows_files import address
    root = address(request['root'])
    started = _started(root)
    if started is None or started['id'] != request['operation'] or started['selection'] != request['delivery']:
        raise ValueError('The setup operation changed; no effect was repeated.')
    phase = request['phase']
    if phase == 'fresh':
        payload.installation(root)
        return await _finish(root, request, fresh=True)
    if phase == 'maintenance':
        result = await upgrade.maintain(root, root / 'new.json', root / 'new', stop=True)
        if result.get('stopped') is not True:
            return _result(root, 'unknown', 'The previous service did not confirm it stopped.')
        result = await upgrade.maintain(root, root / 'new.json', root / 'new')
        if result.get('result') != 'refreshed' and result.get('state') != 'refreshed' and result.get('committed') is not True:
            return _result(root, 'unknown', 'Setup did not confirm the program replacement.', maintenance=result)
        return _result(root, 'installed', 'The program was replaced and remains stopped.')
    if phase == 'legacy':
        from . import windows_service as service
        await asyncio.to_thread(service.command, 'stop', root / 'app')
        result = await upgrade.upgrade(root, root / upgrade.SELECTION)
        if result.get('committed') is not True:
            return _result(root, 'unknown', 'Setup did not confirm the installation upgrade.')
        return await _finish(root, request, fresh=False)
    if phase == 'finish':
        payload.installation(root)
        _cleanup_maintenance(root)
        return await _finish(root, request, fresh=False)
    raise ValueError('Unknown Windows setup phase.')


async def run(value):
    from .windows_files import directory
    from .windows_consumer import _one_at_a_time
    from .consumer_bundles import stage_bundle
    found = await asyncio.to_thread(discover, value['destination'])
    if value['action'] == 'discover' or found.get('status') in {'unknown', 'waiting'}:
        return found
    if not value.get('yes'):
        return {**found, 'status': 'confirmation-required', 'message': 'Set up Amplifier and keep your chats and settings?'}
    if value.get('adoptExisting') and found['kind'] == 'fresh':
        raise ValueError('No existing Amplifier installation was found.')
    source, delivery, manifest = _verified(value)
    root = Path(found['root'])
    operation = uuid.uuid4().hex
    request = {**value, 'root': str(root), 'kind': found['kind'], 'operation': operation}
    # Preserve a deliberately stopped existing installation unless explicitly
    # requested otherwise; fresh setup starts normally.
    if 'startup' not in request and found['kind'] != 'fresh':
        from . import windows_service as service
        observed, _ = service._read(Path(found['home']))
        request['startup'] = observed.get('state') == 4 and observed.get('instances') == 1
    with directory(root, owned_root=root, create=True), _one_at_a_time(root):
        if discover(value['destination']) != found:
            raise ValueError('The installation changed while setup was preparing. Check it again.')
        _not_older(found, delivery)
        started = {'schema': 1, 'kind': 'online-setup', 'id': operation, 'root': str(root),
                   'selection': delivery, 'phase': 'preparing'}
        _write(root, uninstall.STARTED, started)
        if found['kind'] in {'fresh', 'script'}:
            _initial(root, source, delivery, manifest, value)
            python, phase = root / 'host/python/python.exe', 'fresh'
        elif found['kind'] == 'legacy':
            stage_bundle(source, root / 'host', expected_sha256=delivery['manifestSha256'], target=delivery['target'])
            # Earlier Setup already has its verified uv/Git; only add the stable command.
            with directory(root / 'bin', owned_root=root, create=True) as owned:
                command = (source / 'setup/windows/amplifier-unified.exe').read_bytes()
                owned.publish_private('amplifier-unified.exe', command)
            _write(root, upgrade.SELECTION, {'schema': 2, 'kind': payload.KIND,
                   'version': value['version'], 'source': value['revision'], 'delivery': delivery})
            python, phase = root / 'host/python/python.exe', 'legacy'
        else:
            stage_bundle(source, root / 'new', expected_sha256=delivery['manifestSha256'], target=delivery['target'])
            _write(root, 'new.json', {'schema': 2, 'kind': payload.KIND, 'version': value['version'],
                                    'source': value['revision'], 'delivery': delivery})
            python, phase = root / 'new/python/python.exe', 'maintenance'
    result = await _child(root, python, request, phase)
    if phase == 'maintenance' and result.get('status') == 'installed':
        result = await _child(root, root / 'host/python/python.exe', request, 'finish')
    if result.get('status') in {'ready', 'installed'} or result.get('installationComplete') is True:
        with _one_at_a_time(root), directory(root, owned_root=root, create=False) as owned:
            raw = owned.read_private(uninstall.STARTED, limit=1024 * 1024)
            if json.loads(raw) != started:
                raise ValueError('The setup completion operation changed.')
            owned.remove_private(uninstall.STARTED, hashlib.sha256(raw).hexdigest())
    return result


def continue_finish(request_path):
    """Explicitly finish a proven replacement, without replaying it or starting it.

    A newer adapter can validate the installed payload independently. Ordinary
    discovery and setup retries still leave unknown operations alone.
    """
    from contextlib import ExitStack
    from . import windows_files as files, windows_service as service
    from . import windows_launcher_refresh as refresh, application_generations as generations
    from .consumer_updates import validate_delivery
    from .release_channels import channel
    from .windows_consumer import _one_at_a_time
    request_path = Path(request_path)
    if request_path.parent.name != 'temp' or not re.fullmatch(
            r'online-[a-f0-9]{32}-finish\.json', request_path.name):
        raise ValueError('Choose the exact saved Windows setup finish request.')
    root = files.address(request_path.parent.parent)
    home = paths.home(root)
    with _one_at_a_time(root), refresh._lock(home), ExitStack() as pins:
        root_pin = pins.enter_context(files.directory(root, owned_root=root))
        temporary = pins.enter_context(files.directory(root / 'temp', owned_root=root))
        raw = temporary.read_private(request_path.name, limit=128 * 1024)
        request = json.loads(raw)
        operation = request_path.name.removeprefix('online-').removesuffix('-finish.json')
        if (not isinstance(request, dict) or request.get('schemaVersion') != 1 or request.get('action') != 'install'
                or request.get('phase') != 'finish' or request.get('kind') != 'consumer'
                or request.get('root') != str(root) or request.get('operation') != operation
                or request.get('target') != payload.target()):
            raise ValueError('The saved setup finish request does not match this installation.')
        delivery = validate_delivery(request['delivery'], version=request['version'], target=payload.target())
        channel(request['channel'])
        started_raw = root_pin.read_private(uninstall.STARTED, limit=1024 * 1024)
        started = {'schema': 1, 'kind': 'online-setup', 'id': operation, 'root': str(root),
                   'selection': delivery, 'phase': 'preparing'}
        complete_raw = root_pin.read_private(uninstall.COMPLETE, limit=1024 * 1024)
        if json.loads(started_raw) != started or json.loads(complete_raw) != _complete(request):
            raise ValueError('The saved setup has no matching completed payload; its records were kept.')
        remove_started = pins.enter_context(root_pin.removal_private(
            uninstall.STARTED, hashlib.sha256(started_raw).hexdigest()))
        remove_request = pins.enter_context(temporary.removal_private(
            request_path.name, hashlib.sha256(raw).hexdigest()))
        pins.enter_context(root_pin.removal_private(uninstall.COMPLETE, hashlib.sha256(complete_raw).hexdigest()))
        for name in (payload.RECEIPT, payload.QUALIFICATION):
            saved = root_pin.read_private(name, limit=1024 * 1024)
            pins.enter_context(root_pin.removal_private(name, hashlib.sha256(saved).hexdigest()))
        if paths.home(root) != home:
            raise ValueError('The installed data folder changed before setup could finish.')
        _selected(root, request)
        payload.runtime(root)
        services = pins.enter_context(files.directory(home / 'config/services', owned_root=home))
        try:
            services.read_private(refresh.JOURNAL, limit=1024 * 1024)
        except FileNotFoundError:
            pass
        else:
            raise ValueError('An installation operation still needs its saved result checked.')
        refresh_request = refresh.read_json(home, refresh.REQUEST)
        if refresh_request is not None and refresh_request.get('status') != 'closed':
            raise ValueError('A launcher request still needs its saved result checked.')
        if (uninstall.unfinished(root) or os.path.lexists(root / 'new')
                or _raw(root, 'new.json') is not None or generations.active(home) is not None):
            raise ValueError('Another installation selection is present; no finish was repeated.')
        owner = refresh.TaskService(home)
        def stopped():
            observed, spec = service._read(home)
            if (spec != owner.spec or owner.launcher != payload.prefix(root)
                    or observed.get('state') != 3 or observed.get('instances') != 0
                    or owner.handoff_in_flight()):
                raise ValueError('The exact installed task must remain stopped before finishing setup.')
        stopped()
        _finish_entries(root, request)
        stopped()
        remove_started()
        retained = False
        try:
            remove_request()
        except OSError:
            retained = True  # A retained request grants no authority after its operation settled.
    return _result(root, 'installed', 'Setup is complete. Amplifier remains stopped.',
                   home=str(home), installationComplete=True, continued=True, requestRetained=retained)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', required=True, type=Path)
    parser.add_argument('--continue-finish', action='store_true',
                        help='Finish the exact saved completed repair, keeping Amplifier stopped.')
    args = parser.parse_args(argv)
    try:
        # Requests live below the already-private installation, never in a
        # browser download or shared temporary folder.
        request_path = args.request
        root = request_path.parent.parent
        if request_path.parent.name != 'temp' or not re.fullmatch(r'online-[a-f0-9]{32}-(fresh|legacy|maintenance|finish)\.json', request_path.name):
            raise ValueError('The setup child request has an invalid location.')
        if args.continue_finish:
            result = continue_finish(request_path)
        else:
            request = json.loads(paths.raw(root, request_path.relative_to(root)))
            result = asyncio.run(_effect(request))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        result = {'schemaVersion': 1, 'ok': False, 'status': 'unknown',
                  'message': str(error)}
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get('ok') is False else 0


if __name__ == '__main__':
    raise SystemExit(main())
