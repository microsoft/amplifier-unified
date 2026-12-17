"""Native Windows lifecycle behind the shared online setup entry.

Release choice and composition have already finished. This adapter binds those
bytes to the existing private receipt, adoption, maintenance and service owners.
It never changes package indexes, certificate policy or conversation state.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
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


def _preparation(root, started):
    """Recognize the saved request, not a claim that its effect never happened."""
    from .consumer_updates import validate_delivery
    from .release_channels import channel
    stem = 'online-' + started['id']
    raw = paths.raw(root, 'temp/' + stem + '-maintenance.json')
    request = json.loads(raw)
    if (not isinstance(request, dict) or started.get('phase') != 'preparing' or request.get('schemaVersion') != 1
            or request.get('action') != 'install' or request.get('kind') != 'consumer'
            or request.get('phase') != 'maintenance' or request.get('root') != str(root)
            or request.get('operation') != started['id'] or request.get('target') != payload.target()
            or request.get('delivery') != started.get('selection')
            or not isinstance(request.get('revision'), str)
            or not re.fullmatch('[a-f0-9]{40}', request['revision'])
            or not Path(request['payload']).is_absolute()
            or _raw(root, 'temp/' + stem + '-finish.json') is not None):
        raise ValueError('The earlier setup has no matching preparation request.')
    validate_delivery(request['delivery'], version=request['version'], target=payload.target())
    channel(request['channel'])
    selection = {'schema': 2, 'kind': payload.KIND, 'version': request['version'],
                 'source': request['revision'], 'delivery': request['delivery']}
    selected = _raw(root, 'new.json')
    previous = _raw(root, 'temp/' + stem + '-previous.json')
    evidence = json.loads(previous) if previous is not None else None
    if evidence is not None:
        if (not isinstance(evidence, dict) or evidence.get('schema') != 1 or evidence.get('kind') != 'online-preparation'
                or evidence.get('outcome') != 'unverified' or evidence.get('started') != started
                or evidence.get('startedSha256') != hashlib.sha256(paths.raw(root, uninstall.STARTED)).hexdigest()
                or evidence.get('requestSha256') != hashlib.sha256(raw).hexdigest()
                or json.loads(evidence['selection']) != selection
                or not isinstance(evidence.get('stage'), list) or len(evidence['stage']) != 5
                or any(type(part) is not int or part < 0 for part in evidence['stage'])):
            raise ValueError('The saved preparation cleanup identity changed.')
        if 'setupBaseline' in evidence:
            baseline = evidence['setupBaseline']
            if (not isinstance(baseline, dict)
                    or not isinstance(baseline.get('manifestSha256'), str)
                    or not re.fullmatch('[a-f0-9]{64}', baseline['manifestSha256'])
                    or not isinstance(baseline.get('snapshot'), dict)):
                raise ValueError('The saved preparation cleanup identity changed.')
        if selected is None:
            if os.path.lexists(root / 'new'):
                raise ValueError('The saved selection is missing while its stage still exists.')
        elif selected.decode() != evidence['selection']:
            raise ValueError('The saved preparation selection changed.')
    elif selected is None:
        raise ValueError('The earlier setup has no staged selection.')
    if selected is not None and json.loads(selected) != selection:
        raise ValueError('The staged selection differs from the earlier setup request.')
    return request, raw, selected, previous, evidence


def _desktop_finish(root, started):
    """Recognize an exact replaced payload whose native app finish is pending.

    This is discovery evidence only. Explicit Repair repeats all checks under
    the existing setup/refresh locks before finishing any saved entry.
    """
    from . import windows_consumer_desktop as desktop
    from .consumer_updates import validate_delivery
    from .release_channels import channel
    raw = paths.raw(root, 'temp/online-' + started['id'] + '-finish.json')
    request = json.loads(raw)
    if (not isinstance(request, dict) or request.get('schemaVersion') != 1
            or request.get('action') != 'install' or request.get('kind') != 'consumer'
            or request.get('phase') != 'finish' or request.get('root') != str(root)
            or request.get('operation') != started['id'] or request.get('target') != payload.target()):
        raise ValueError('The saved native app finish request changed.')
    delivery = validate_delivery(request['delivery'], version=request['version'], target=payload.target())
    channel(request['channel'])
    if started != {'schema': 1, 'kind': 'online-setup', 'id': request['operation'],
                   'root': str(root), 'selection': delivery, 'phase': 'preparing'}:
        raise ValueError('The saved native app finish selection changed.')
    selected = request.get('desktopSelection')
    if (not isinstance(selected, dict)
            or set(selected) != {'source', 'version', 'target', 'manifestSha256', 'entrypoint'}
            or not re.fullmatch('[a-f0-9]{40}', selected.get('source', ''))
            or desktop._version(selected.get('version')) is None
            or selected.get('target') != request['target'] or selected.get('entrypoint') != 'Amplifier.exe'
            or not re.fullmatch('[a-f0-9]{64}', selected.get('manifestSha256', ''))):
        raise ValueError('The saved native app selection is invalid.')
    complete = json.loads(paths.raw(root, uninstall.COMPLETE))
    if (not isinstance(complete, dict) or complete.get('schema') != 1 or complete.get('packaged') is not True
            or not re.fullmatch(r'\d+\.\d+\.\d+', complete.get('version', ''))
            or not re.fullmatch('[a-f0-9]{40}', complete.get('revision', ''))
            or desktop.installed(root) not in (None, selected)
            or tuple(map(int, complete['version'].split('.'))) > tuple(map(int, request['version'].split('.')))):
        raise ValueError('The earlier setup completion record changed.')
    if os.path.lexists(root / 'new') or _raw(root, 'new.json') is not None:
        raise ValueError('The earlier setup still has a replacement stage.')
    _selected(root, request)
    return request, raw


def _interrupted(root, started):
    """Discovery can offer explicit repair; it grants no cleanup authority."""
    if started.get('phase') == 'native':
        return _result(root, 'unknown', 'The native app update is unfinished. Check its saved finish request.',
                       kind='consumer', nativeOnly=True,
                       operation={'id': started['id'], 'root': str(root), 'phase': 'finish'})
    try:
        _preparation(root, started)
        from .release_channel_settings import read_saved
        home = paths.home(root)
        return _result(root, 'repair-available',
                       'An earlier setup did not finish. Run Setup with Repair to check and replace its unused files.',
                       kind='consumer', home=str(home), channel=read_saved(home) or 'recommended',
                       operation={'id': started['id'], 'root': str(root)})
    except (OSError, ValueError, KeyError, TypeError):
        try:
            pending, _ = _desktop_finish(root, started)
            return _result(root, 'repair-available',
                           'The earlier setup did not finish its app. Choose Repair to finish it and install the selected update.',
                           kind='consumer', home=str(paths.home(root)),
                           channel=pending['channel'], operation={'id': started['id'], 'root': str(root), 'phase': 'finish'})
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return _result(root, 'unknown', 'Setup was interrupted. Check its saved operation before another attempt.',
                       kind='consumer', operation={'id': started['id'], 'root': str(root)})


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
            return _interrupted(root, started)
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
                return _interrupted(owner, pending)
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


def _pending_journal_current(root, home, operation):
    """Derive pre-maintenance version order only from a verified unfinished setup journal."""
    from . import windows_files as files, windows_launcher_refresh as refresh
    started = _started(root)
    if started is None or operation != {'id': started['id'], 'root': str(root)}:
        raise ValueError('The earlier setup operation changed. Check it again.')
    _request, _raw_request, selection, _previous, _evidence = _preparation(root, started)
    if selection is None:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
    with files.directory(home / 'config/services', owned_root=home) as services:
        try:
            raw_journal = services.read_private(refresh.JOURNAL, limit=1024 * 1024)
        except FileNotFoundError as error:
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
    journal = json.loads(raw_journal)
    owner = refresh.TaskService(home)
    refresh._outside(owner)
    expected_setup = {
        'root': str(root), 'selection': str(root / 'new.json'),
        'payload': str(root / 'new'), 'selectionSha256': hashlib.sha256(selection).hexdigest(),
    }
    registration = getattr(owner, 'registration', None) or owner.spec.registration_id
    if (not isinstance(journal, dict) or journal.get('schema') != 1 or journal.get('done') is True
            or journal.get('setup') != expected_setup or journal.get('registration') != registration):
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
    try:
        upgrade._maintenance_journal(root, expected_setup, journal)
    except (ValueError, refresh.Refused) as error:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
    saved_pointer = refresh._saved_pointer(journal)
    if saved_pointer is not None:
        pointer_value = json.loads(saved_pointer)
        if isinstance(pointer_value, dict) and isinstance(pointer_value.get('version'), str):
            return pointer_value
    receipt_b64 = journal['consumer'].get(payload.RECEIPT)
    if receipt_b64 is None:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
    saved_receipt = json.loads(base64.b64decode(receipt_b64.encode('ascii'), validate=True))
    return payload.read(root, saved_receipt)


def _current(found):
    """Use the installed owner for both the offer and locked order check."""
    if found['kind'] == 'fresh':
        return None
    from . import application_generations as generations
    from .windows_launcher_refresh import launcher_facts
    home = Path(found['home'])
    # The pointer and its qualification identify the selected version. Repair
    # replaces it with independently verified bytes; damaged old code need not
    # be executable merely to establish ordering.
    try:
        current = generations.active(home)
        if current is None and found['kind'] == 'consumer':
            current = payload.record(home)
    except (ValueError, FileNotFoundError):
        if found['kind'] != 'consumer' or found.get('status') != 'repair-available':
            raise
        return _pending_journal_current(Path(found['root']), home, found.get('operation'))
    if current is None and found['kind'] == 'script':
        binding = found['selection']['bootstrap']
        current = launcher_facts(binding['prefix'])
        if current['identity'] != binding:
            raise ValueError('The original application changed while setup was preparing.')
    elif current is None:
        root = Path(found['root'])
        current, _ = upgrade._legacy(root, {name: upgrade._read(root, name) for name in upgrade.FILES})
    return current


def _not_older(found, delivery, version):
    """Recheck saved installation order under Setup's existing exclusion."""
    from .consumer_online_setup import selection_order
    if selection_order(delivery, version, _current(found)) == 'ahead':
        raise ValueError('This installation is newer than the selected channel. Its files were kept.')


def _directory_witness(path, *, owned_root):
    # Reuse the canonical opened, ACL-checked directory pins, not a later
    # path-only stat. No handle or filesystem identity leaves the backend.
    from .windows_files import directory
    # An absent installation's existing parent is traversal, not private app
    # storage. Keep that distinction at confirmation and after root creation.
    with directory(owned_root, owned_root=owned_root, allow_missing=True) as pinned:
        pinned._check()
        for part, _, identity, _ in pinned._pins:
            if part == path:
                return list(identity)
        raise ValueError('The installation parent changed while setup was preparing.')


def _confirmation_authority(found):
    from . import application_generations as generations, windows_service as service
    root = Path(found['root'])
    ancestor = root
    while not os.path.lexists(ancestor):
        ancestor = ancestor.parent
    authority = {'channel': found.get('channel', 'recommended'),
                 'root': {'present': os.path.lexists(root), 'path': str(ancestor),
                          'identity': _directory_witness(ancestor, owned_root=root)}, 'files': {name: None for name in
                     (payload.RECEIPT, payload.QUALIFICATION, uninstall.COMPLETE, uninstall.STARTED, 'new.json')}}
    if os.path.lexists(root):
        names = list(authority['files'])
        operation = found.get('operation')
        if operation:
            stem = 'temp/online-' + operation['id']
            names.extend(stem + suffix for suffix in ('-maintenance.json', '-finish.json', '-previous.json'))
        for name in names:
            raw = _raw(root, name)
            authority['files'][name] = hashlib.sha256(raw).hexdigest() if raw is not None else None
    home = Path(found['home']) if found.get('home') else None
    observed, spec = service._read(home) if home else service._read()
    authority['service'] = {key: observed.get(key) for key in ('xml', 'state', 'instances')}
    authority['service']['registered'] = spec is not None
    if home is not None:
        for name, raw in (('homeBinding', _raw(home, paths.BINDING)),
                          ('application', generations.binding_bytes(home))):
            authority['files'][name] = hashlib.sha256(raw).hexdigest() if raw is not None else None
    return authority


def _bound_discovery(destination, *, reserved=None):
    found = discover(destination)
    authority = _confirmation_authority(found)
    if reserved is not None:
        # Only the initially absent, now exclusively pinned empty folder was
        # reserved by this call. Everything else remains the original witness.
        if _directory_witness(Path(reserved['path']), owned_root=Path(found['root'])) != reserved['identity']:
            raise ValueError('The installation parent changed while setup was preparing.')
        authority['root'] = reserved
    if found.get('kind') != 'script':
        found = {**found, 'selection': {'schemaVersion': 1,
                 'identity': hashlib.sha256(_json(authority)).hexdigest()}}
    return found, authority


def _require_bound(confirmed):
    if confirmed is None:
        return
    from .consumer_online_setup import require_confirmation
    value = confirmed
    found, authority = _bound_discovery(value['destination'])
    require_confirmation(value, found, authority)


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


CHILD_TIMEOUT = 7200  # Real Windows Defender scanning can push multi-GB maintenance past 30 min; inner commands keep tight timeouts.


async def _child(root, python, request, phase):
    from .windows_files import directory
    name = 'online-' + request['operation'] + '-' + phase + '.json'
    with directory(root / 'temp', owned_root=root, create=True) as owned:
        raw = _json({**request, 'phase': phase})
        owned.publish_private(name, raw)
    command = [str(python), '-I', '-B', '-m', 'amplifier_web.consumer_online_windows',
               '--request', str(root / 'temp' / name)]
    result = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True,
        timeout=CHILD_TIMEOUT, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'UV_NO_INDEX': '1', 'PIP_NO_INDEX': '1'})
    if len(result.stdout) > 128 * 1024:
        raise ValueError('Setup returned an invalid result. Its saved operation was retained.')
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or response.get('schemaVersion') != 1:
        raise ValueError('Setup returned no confirmed result. Its saved operation was retained.')
    if result.returncode or response.get('ok') is False:
        return response
    if request.get('nativeOnly') is True:
        return response  # Its phased finish record remains the original outcome witness.
    with directory(root / 'temp', owned_root=root, create=False) as owned:
        owned.remove_private(name, hashlib.sha256(raw).hexdigest())
    return response


def _complete(request, *, root=None):
    from . import windows_consumer_desktop as desktop
    selected = desktop.completion(request.get('desktopSelection'),
        recipe=request.get('delivery', {}).get('recipe'),
        shell=request.get('shellSelection'),
        previous=desktop.installed_record(root) if root is not None else None)
    return {'schema': 1, 'version': request['version'], 'revision': request['revision'], 'packaged': True,
            **({'desktop': selected} if selected is not None else {}),
            'releaseChannel': request['channel'], 'channelSetupOperation': request['operation']}


def _selected(root, request):
    current = payload.record(paths.home(root))
    if any(current[name] != request[name] for name in ('version', 'revision', 'delivery')):
        raise ValueError('The installed payload differs from the saved setup selection.')
    return current


def _finish_entries(root, request, *, pending_desktop=None):
    """The same confirmed shell finish for a repair and its explicit continuation."""
    from .windows_consumer import _one_at_a_time, integrate
    from . import windows_consumer_shell as shell
    home = paths.home(root)
    with _one_at_a_time(root):
        current = _selected(root, request)
        from . import windows_consumer_desktop as desktop
        desktop.install(root, request, pending=pending_desktop)
        complete = _complete(request, root=root)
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
                not request.get('noOpen') and result.get('browser', {}).get('opened') is not True
                and result.get('native', {}).get('opened') is not True):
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


def _completed_non_setup_journal(raw):
    """True only for a completed non-setup launcher-refresh journal left after unlink failed."""
    try:
        saved = json.loads(raw)
    except ValueError:
        return False
    return (isinstance(saved, dict) and saved.get('schema') == 1
            and saved.get('done') is True and saved.get('setup') is None)


def _settled_preparation_journal(root, owner, selection, raw_journal):
    """Classify an existing launcher-refresh journal during abandoned-setup retirement.

    Returns ``(settled_setup_journal, should_delete_journal)``. Fails closed on
    any unfinished, malformed, or mismatched setup journal so unfinished
    maintenance can never be discarded.
    """
    if raw_journal is None or _completed_non_setup_journal(raw_journal):
        return None, False
    if selection is None:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
    try:
        journal = json.loads(raw_journal)
    except ValueError as error:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
    selection_hash = hashlib.sha256(selection).hexdigest()
    expected_setup = {
        'root': str(root), 'selection': str(root / 'new.json'),
        'payload': str(root / 'new'), 'selectionSha256': selection_hash,
    }
    registration = getattr(owner, 'registration', None) or owner.spec.registration_id
    if (not isinstance(journal, dict) or journal.get('schema') != 1
            or journal.get('done') is not True
            or journal.get('result') not in {'refreshed', 'rolled-back', 'unchanged'}
            or journal.get('setup') != expected_setup or journal.get('registration') != registration):
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
    from . import windows_launcher_refresh as refresh
    try:
        upgrade._maintenance_journal(root, expected_setup, journal)
    except (ValueError, refresh.Refused) as error:
        raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
    return journal, True


_ROLLBACK_AUTHORITY_FILES = frozenset({payload.RECEIPT, payload.QUALIFICATION, 'application'})


def _stale_completed_setup_journal(root, owner, raw_journal, *, active_setup=None):
    """True only for a verified completed rolled-back/unchanged earlier Setup journal.

    Never matches unfinished journals, completed ``refreshed`` journals,
    non-setup journals, foreign registrations, malformed records, a journal
    matching the active abandoned preparation (whose ``setupBaseline`` proof is
    consumed by ``_retire_preparation``), or a journal carrying a
    ``setupBaseline`` proof still needed because the current host cannot pass
    normal ``payload.runtime(root)`` validation.
    """
    if raw_journal is None:
        return False
    try:
        journal = json.loads(raw_journal)
    except ValueError:
        return False
    setup = journal.get('setup') if isinstance(journal, dict) else None
    registration = getattr(owner, 'registration', None) or owner.spec.registration_id
    if (not isinstance(journal, dict)
            or journal.get('schema') != 1
            or journal.get('packaged') is not True
            or journal.get('done') is not True
            or journal.get('result') not in {'rolled-back', 'unchanged'}
            or journal.get('registration') != registration
            or journal.get('root') != str(root)
            or journal.get('prefix') != str(payload.prefix(root))
            or not isinstance(setup, dict)
            or set(setup) != {'root', 'selection', 'payload', 'selectionSha256'}
            or setup.get('root') != str(root)
            or setup.get('selection') != str(root / 'new.json')
            or setup.get('payload') != str(root / 'new')
            or not isinstance(setup.get('selectionSha256'), str)
            or not re.fullmatch('[a-f0-9]{64}', setup['selectionSha256'])):
        return False
    if active_setup is not None and setup == active_setup:
        return False
    from . import windows_launcher_refresh as refresh
    try:
        upgrade._maintenance_journal(root, setup, journal)
    except (ValueError, refresh.Refused):
        return False
    if journal.get('setupBaseline') is not None:
        # Preserve the only baseline proof if the installed host is damaged and
        # cannot pass full runtime verification on its own.
        try:
            payload.runtime(root)
        except (OSError, ValueError):
            return False
    return True


def _rebind_after_reconcile(confirmed, before_found, before_authority, *, restored, expected_pointer_sha256):
    """Rebind confirmation inside held exclusions to the exact verified postimage."""
    from .consumer_online_setup import confirmation
    after_found, after_authority = _bound_discovery(confirmed['destination'])
    before_files = before_authority.get('files', {})
    after_files = after_authority.get('files', {})
    if (after_found.get('root') != before_found.get('root')
            or after_found.get('home') != before_found.get('home')
            or after_found.get('operation') != before_found.get('operation')
            or after_found.get('status') != before_found.get('status')
            or after_authority.get('channel') != before_authority.get('channel')
            or after_authority.get('root') != before_authority.get('root')
            or after_authority.get('service') != before_authority.get('service')
            or set(after_files) != set(before_files)):
        raise ValueError('The installation changed unexpectedly while reconciling stopped recovery artifacts. Its files were kept.')
    for key, before_value in before_files.items():
        if key == 'application' and restored:
            if after_files.get('application') != expected_pointer_sha256:
                raise ValueError('The application selection changed unexpectedly while reconciling stopped recovery artifacts. Its files were kept.')
        elif after_files.get(key) != before_value:
            raise ValueError('The installation changed unexpectedly while reconciling stopped recovery artifacts. Its files were kept.')
    rebound = {**confirmed, 'selection': after_found['selection']}
    rebound['confirmation'] = confirmation(rebound, after_found, after_authority)
    return after_found, after_authority, rebound


def _reconcile_stopped_repair_artifacts(
    root, home, *, confirmed=None, before_found=None, before_authority=None, check_order=None
):
    """Reconcile stale recovery/restart/completed-rollback artifacts on a confirmed stopped task.

    Called only by explicit `Setup --repair` on an owned consumer installation
    when the task is confirmed stopped (`state == 3`, `instances == 0`, no live
    run, exclusive `repair_lock` held, and zero live process references).
    """
    from contextlib import ExitStack
    from . import (
        application_generations as generations,
        application_retention,
        windows_app_recovery as recovery,
        windows_files as files,
        windows_launcher_refresh as refresh,
        windows_service as service,
        windows_task_runtime as runtime,
    )
    from .reset import repair_lock
    from .windows_consumer import _one_at_a_time

    noop = {
        'changed': False, 'restored': False,
        'found': before_found, 'authority': before_authority, 'confirmed': confirmed,
    }
    services_dir = home / 'config/services'
    if not any(
        os.path.lexists(services_dir / name)
        for name in (recovery.FILE, runtime.RESTART, refresh.JOURNAL)
    ):
        return noop

    with _one_at_a_time(root), refresh._lock(home), ExitStack() as pins:
        current_found, current_authority, current_confirmed = before_found, before_authority, confirmed
        _require_bound(current_confirmed)
        if check_order is not None:
            check_order()
        if uninstall.unfinished(root):
            return noop
        owner = refresh.TaskService(home)
        refresh._outside(owner)
        if owner.launcher != payload.prefix(root) or owner.run() is not None:
            return noop
        observed, spec = service._read(home)
        if (spec != owner.spec or getattr(spec, 'supervised', True) is not True
                or observed.get('state') != 3 or observed.get('instances') != 0):
            return noop
        task_xml = observed.get('xml')
        try:
            services = pins.enter_context(files.directory(home / 'config/services', owned_root=home, create=False))
        except FileNotFoundError:
            return noop

        raw_recovery = recovery._read_private_or_none(services, recovery.FILE, limit=recovery.LIMIT)
        raw_restart = recovery._read_private_or_none(services, runtime.RESTART, limit=runtime.LIMIT)
        raw_journal = recovery._read_private_or_none(services, refresh.JOURNAL, limit=1024 * 1024)

        parsed_recovery = recovery._parse_owned_recovery(raw_recovery, spec)
        parsed_restart = recovery._parse_owned_restart(raw_restart, spec)
        has_stale_handoff = (
            (parsed_recovery is not None and parsed_recovery['status'] in {'prepared', 'restoring'})
            or parsed_restart is not None
        )
        active_setup = None
        started = _started(root)
        if started is not None:
            selection = _raw(root, 'new.json')
            if selection is not None:
                active_setup = {
                    'root': str(root),
                    'selection': str(root / 'new.json'),
                    'payload': str(root / 'new'),
                    'selectionSha256': hashlib.sha256(selection).hexdigest(),
                }
        has_stale_journal = _stale_completed_setup_journal(root, owner, raw_journal, active_setup=active_setup)
        if not has_stale_handoff and not has_stale_journal:
            return noop

        pins.enter_context(repair_lock(home))
        references = [str(root / 'host'), *_home_process_references(home)]
        target = generations.active(home)
        if target is not None:
            references.append(str(target['prefix']))

        def _before_effect():
            _require_bound(current_confirmed)
            if check_order is not None:
                check_order()
            if uninstall.unfinished(root) or owner.run() is not None:
                raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')

        changed = False
        restored = False

        def _on_restored(pointer_sha256):
            nonlocal current_found, current_authority, current_confirmed, restored
            restored = True
            if current_confirmed is not None:
                current_found, current_authority, current_confirmed = _rebind_after_reconcile(
                    current_confirmed, current_found, current_authority,
                    restored=True, expected_pointer_sha256=pointer_sha256,
                )

        if has_stale_handoff:
            result = recovery.reconcile_stopped(
                spec, task_xml, references=references,
                before_effect=_before_effect, on_restored=_on_restored,
            )
            if result.get('reconciled'):
                changed = True

        if has_stale_journal:
            def _confirm_stopped_for_journal():
                # Run blocking process enumeration and caller admission FIRST,
                # then immediately recheck live task/runtime/receipt state so a
                # task started during either step can never slip past deletion.
                if application_retention.process_references(references):
                    raise ValueError('The installation or earlier setup is still in use. Keep its files until it has stopped.')
                _before_effect()
                now_observed, now_spec = service._read(home)
                if (paths.home(root) != home or now_spec != owner.spec
                        or now_observed.get('xml') != task_xml
                        or now_observed.get('state') != 3 or now_observed.get('instances') != 0
                        or owner.run() is not None or uninstall.unfinished(root)
                        or recovery._read_private_or_none(services, refresh.JOURNAL, limit=1024 * 1024) != raw_journal):
                    raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')

            _confirm_stopped_for_journal()
            delete_journal = pins.enter_context(
                services.removal_private(refresh.JOURNAL, hashlib.sha256(raw_journal).hexdigest())
            )
            _confirm_stopped_for_journal()
            delete_journal()
            changed = True

        if changed and current_confirmed is not None and not restored:
            # Cleanup-only reconciliation must leave all authority witnesses
            # (including the application pointer) byte-for-byte unchanged.
            current_found, current_authority, current_confirmed = _rebind_after_reconcile(
                current_confirmed, current_found, current_authority,
                restored=False, expected_pointer_sha256=None,
            )

        return {
            'changed': changed, 'restored': restored,
            'found': current_found, 'authority': current_authority, 'confirmed': current_confirmed,
        }


def _rebind_after_rollback(confirmed, before_found, before_authority):
    """Rebind confirmation after rollback, allowing only rollback-owned receipt/pointer deltas."""
    from .consumer_online_setup import confirmation
    after_found, after_authority = _bound_discovery(confirmed['destination'])
    if (after_found.get('root') != before_found.get('root')
            or after_found.get('home') != before_found.get('home')
            or after_found.get('operation') != before_found.get('operation')
            or after_found.get('status') != 'repair-available'
            or after_authority.get('channel') != before_authority.get('channel')
            or after_authority.get('root') != before_authority.get('root')
            or after_authority.get('service') != before_authority.get('service')
            or set(after_authority.get('files', {})) != set(before_authority.get('files', {}))
            or any(after_authority['files'][key] != before_authority['files'][key]
                   for key in before_authority['files'] if key not in _ROLLBACK_AUTHORITY_FILES)):
        raise ValueError('The installation changed unexpectedly while restoring its unfinished repair. Its files were kept.')
    rebound = {**confirmed, 'selection': after_found['selection']}
    rebound['confirmation'] = confirmation(rebound, after_found, after_authority)
    return rebound


async def _recover_unfinished_preparation_journal_locked(root, home, operation, *, confirmed=None):
    """Roll back an interrupted matching setup-owned refresh journal under the held install/refresh locks.

    Called inside `_retire_preparation`'s single exclusion scope before pinning
    `RECEIPT`/`QUALIFICATION` or validating `host/`, because an interrupted
    maintenance child can leave `host/` and receipts mid-replacement alongside
    `done: None`. Fails closed on any malformed, foreign, active, or unverified
    journal.
    """
    from contextlib import ExitStack
    from . import windows_files as files, windows_launcher_refresh as refresh
    from . import application_retention
    from .reset import repair_lock
    with ExitStack() as pins:
        _require_bound(confirmed)
        started = _started(root)
        if started is None or operation != {'id': started['id'], 'root': str(root)}:
            raise ValueError('The earlier setup operation changed. Check it again.')
        request, _raw_request, selection, _previous, _evidence = _preparation(root, started)
        services = pins.enter_context(files.directory(home / 'config/services', owned_root=home))

        def _read_journal_bytes():
            try:
                return services.read_private(refresh.JOURNAL, limit=1024 * 1024)
            except FileNotFoundError:
                return None

        raw_journal = _read_journal_bytes()
        if raw_journal is None or _completed_non_setup_journal(raw_journal):
            return False
        try:
            journal = json.loads(raw_journal)
        except ValueError as error:
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
        if isinstance(journal, dict) and journal.get('done') is True:
            return False
        if selection is None:
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
        owner = refresh.TaskService(home)
        refresh._outside(owner)
        selection_hash = hashlib.sha256(selection).hexdigest()
        expected_setup = {
            'root': str(root), 'selection': str(root / 'new.json'),
            'payload': str(root / 'new'), 'selectionSha256': selection_hash,
        }
        registration = getattr(owner, 'registration', None) or owner.spec.registration_id
        if (not isinstance(journal, dict) or journal.get('schema') != 1
                or journal.get('setup') != expected_setup or journal.get('registration') != registration):
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
        try:
            upgrade._maintenance_journal(root, expected_setup, journal)
        except (ValueError, refresh.Refused) as error:
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
        if owner.run() is not None or owner.handoff_in_flight() or uninstall.unfinished(root):
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
        pins.enter_context(files.directory(root, owned_root=root))
        guarded = upgrade._StoppedService(root, home, owner, journal['setupTask'])
        guarded.running()
        pins.enter_context(repair_lock(home))
        prev_path, host_path, unused_path = Path(journal['previous']), root / 'host', Path(journal['unused'])

        def _dir_identity(path):
            if os.path.islink(path):
                raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                return None
            if getattr(st, 'st_file_attributes', 0) & 0x400:
                raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
            return (st.st_dev, st.st_ino)

        before_dirs = (_dir_identity(prev_path), _dir_identity(host_path), _dir_identity(unused_path))
        stem = 'online-' + started['id']
        references = [
            str(root / 'new'),
            str(host_path),
            str(root / 'temp' / (stem + '-maintenance.json')),
            str(Path(request['payload'])),
            str(prev_path),
            str(unused_path),
            *_home_process_references(home),
        ]
        if await asyncio.to_thread(application_retention.process_references, references):
            raise ValueError('The installation or earlier setup is still in use. Keep its files until it has stopped.')
        if (paths.home(root) != home or _read_journal_bytes() != raw_journal
                or _started(root) != started or owner.run() is not None
                or owner.handoff_in_flight() or uninstall.unfinished(root)
                or (_dir_identity(prev_path), _dir_identity(host_path), _dir_identity(unused_path)) != before_dirs):
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')
        try:
            upgrade._maintenance_journal(root, expected_setup, journal)
        except (ValueError, refresh.Refused) as error:
            raise ValueError('The current installation or an unfinished operation changed. Its files were kept.') from error
        guarded.running()
        _require_bound(confirmed)
        result = await refresh._undo(guarded, home, journal, 0, earlier=True)
        if result.get('settled') is not True or result.get('state') == 'rollback-incomplete':
            raise ValueError('The unfinished installation repair could not be restored. Its files were kept.')
        return True


def _home_process_references(home):
    """Executable/runtime directories under `home` owned by Amplifier.

    Never pass raw `str(home)` to Windows command-line scanning: unrelated user
    apps launched from `<home>/chats/.../files/` would falsely block Setup.
    """
    return [str(home / name) for name in ('updates', 'runtime', 'bin')]


def _validate_restored_baseline(root, current, settled_journal):
    """Validate a rolled-back setup baseline against its saved observed-byte proof."""
    baseline = settled_journal.get('setupBaseline')
    if (not isinstance(baseline, dict)
            or baseline.get('manifestSha256') != current['delivery'].get('manifestSha256')
            or not isinstance(baseline.get('snapshot'), dict)):
        raise ValueError('The restored installation baseline does not match its saved repair proof.')
    observed = payload.repair_snapshot(root / 'host', expected_sha256=baseline['manifestSha256'])
    if observed != baseline['snapshot']:
        raise ValueError('The restored installation baseline changed. Its files were kept.')


async def _retire_preparation(root, operation, *, confirmed=None):
    """Retire only an unused stage beside a verified running or stopped install.

    No missing historical result is inferred. The earlier request and its
    unverified outcome stay in temp; a subsequent install is a new operation.
    """
    from contextlib import ExitStack
    from . import windows_files as files, windows_removal as removal, windows_launcher_refresh as refresh
    from . import application_generations as generations, application_retention, installation_health
    from .windows_consumer import _one_at_a_time
    from .consumer_bundles import validate_bundle
    from . import windows_service as service
    home = paths.home(root)
    with _one_at_a_time(root), refresh._lock(home):
        before_found, before_authority = (None, None)
        if confirmed is not None:
            from .consumer_online_setup import require_confirmation
            before_found, before_authority = _bound_discovery(confirmed['destination'])
            require_confirmation(confirmed, before_found, before_authority)
        recovered = await _recover_unfinished_preparation_journal_locked(root, home, operation, confirmed=confirmed)
        if recovered and confirmed is not None:
            confirmed = _rebind_after_rollback(confirmed, before_found, before_authority)
        with ExitStack() as pins:
            _require_bound(confirmed)
            started = _started(root)
            if started is None or operation != {'id': started['id'], 'root': str(root)}:
                raise ValueError('The earlier setup operation changed. Check it again.')
            request, raw_request, selection, previous, evidence = _preparation(root, started)
            stem = 'online-' + started['id']
            root_pin = pins.enter_context(files.directory(root, owned_root=root))
            temporary = pins.enter_context(files.directory(root / 'temp', owned_root=root))
            raw_started = root_pin.read_private(uninstall.STARTED, limit=1024 * 1024)
            delete_started = pins.enter_context(root_pin.removal_private(
                uninstall.STARTED, hashlib.sha256(raw_started).hexdigest()))
            pins.enter_context(temporary.removal_private(stem + '-maintenance.json', hashlib.sha256(raw_request).hexdigest()))
            if selection is not None:
                delete_selection = pins.enter_context(root_pin.removal_private('new.json', hashlib.sha256(selection).hexdigest()))
            if previous is not None:
                pins.enter_context(temporary.removal_private(stem + '-previous.json', hashlib.sha256(previous).hexdigest()))
            # Keep the current software/qualification and completion witnesses
            # unchanged while checking health and deleting only abandoned staging.
            for name in (payload.RECEIPT, payload.QUALIFICATION, uninstall.COMPLETE):
                saved = root_pin.read_private(name, limit=1024 * 1024)
                pins.enter_context(root_pin.removal_private(name, hashlib.sha256(saved).hexdigest()))
            owner = refresh.TaskService(home)
            refresh._outside(owner)
            run = owner.run()
            if owner.launcher != payload.prefix(root):
                raise ValueError('The current installation and its task launcher differ.')
            services = pins.enter_context(files.directory(home / 'config/services', owned_root=home))

            def _read_journal_bytes():
                try:
                    return services.read_private(refresh.JOURNAL, limit=1024 * 1024)
                except FileNotFoundError:
                    return None

            raw_journal = _read_journal_bytes()
            settled_journal, retire_journal = _settled_preparation_journal(root, owner, selection, raw_journal)
            delete_journal = (
                pins.enter_context(services.removal_private(refresh.JOURNAL, hashlib.sha256(raw_journal).hexdigest()))
                if retire_journal else None
            )
            current = payload.record(home)
            rolled_back_journal = (
                settled_journal is not None
                and settled_journal.get('result') in {'rolled-back', 'unchanged'}
                and settled_journal.get('setupBaseline') is not None
            )
            baseline_record = (
                settled_journal if rolled_back_journal else
                evidence if raw_journal is None and evidence is not None and isinstance(evidence.get('setupBaseline'), dict) else
                None
            )
            rolled_back_baseline = baseline_record is not None
            if rolled_back_baseline:
                _validate_restored_baseline(root, current, baseline_record)
            else:
                payload.runtime(root)
            target = generations.active(home)
            if target is not None:
                if target['bootstrap'] != current['installation']:
                    raise ValueError('The active app belongs to another installation.')
                if not rolled_back_baseline:
                    generations.verify_candidate(target)
            stopped_task = None
            if run is None:
                observed, spec = upgrade._stopped(root, home=home)
                if spec != owner.spec:
                    raise ValueError('The current installation task changed. Its files were kept.')
                stopped_task = observed['xml']

            def unchanged():
                observed, spec = (upgrade._stopped(root, stopped_task, home=home)
                                  if run is None else service._read(home))
                pending = refresh.read_json(home, refresh.REQUEST)
                if (paths.home(root) != home or spec != owner.spec
                        or (observed.get('state'), observed.get('instances')) != ((3, 0) if run is None else (4, 1))
                        or owner.run() != run or owner.handoff_in_flight() or uninstall.unfinished(root)
                        or _read_journal_bytes() != raw_journal
                        or pending is not None and pending.get('status') != 'closed'
                        or generations.active(home) != target or payload.record(home) != current
                        or _started(root) != started):
                    raise ValueError('The current installation or an unfinished operation changed. Its files were kept.')

            unchanged()
            if run is not None:
                selected = target or current
                health = await installation_health.status(home, expected={
                    key: selected[key] for key in ('version', 'revision')})
                if (health.get('ok') is not True or health.get('processVerified') is not True
                        or health.get('pid') != run['pid'] or health.get('created') != run['created']):
                    raise ValueError('The current installation did not confirm its private authenticated health.')
            references = [str(root / 'new'), str(root / 'temp' / (stem + '-maintenance.json')),
                          str(Path(request['payload']))]
            if run is None:
                # Task state alone cannot establish that its old host or workers
                # exited. Acquire the exclusive repair_lock so a manually launched
                # foreground host (holding repair_lock(home, shared=True)) blocks
                # stopped recovery, while narrower subpath references avoid false
                # matches on unrelated user apps under <home>/chats/.../files/.
                from .reset import repair_lock
                pins.enter_context(repair_lock(home))
                references.extend((str(root / 'host'), *_home_process_references(home)))
                if target is not None:
                    references.append(str(target['prefix']))
            with removal.folder(root) as owned:
                if evidence is None:
                    identity = owned.identity('new')
                    with files.directory(root / 'new', owned_root=root):
                        manifest = validate_bundle(root / 'new', expected_sha256=request['delivery']['manifestSha256'], target=payload.target())
                    if (manifest['version'] != request['version'] or manifest['source'] != request['revision']
                            or owned.identity('new') != identity):
                        raise ValueError('The earlier staged payload changed.')
                    evidence = {'schema': 1, 'kind': 'online-preparation', 'outcome': 'unverified',
                                'started': started, 'startedSha256': hashlib.sha256(raw_started).hexdigest(),
                                'requestSha256': hashlib.sha256(raw_request).hexdigest(),
                                'selection': selection.decode(), 'stage': identity,
                                **({'setupBaseline': settled_journal['setupBaseline']} if rolled_back_journal else {})}
                # Observe processes after the potentially long payload verification,
                # then recheck the exact task and operation immediately before removal.
                if await asyncio.to_thread(application_retention.process_references, references):
                    raise ValueError('The installation or earlier setup is still in use. Keep its files until it has stopped.')
                unchanged()
                _require_bound(confirmed)
                if previous is None:
                    # This finite copy never supplies authority to stop/replace a
                    # host. Partial removal can continue only for this same identity.
                    temporary.publish_private(stem + '-previous.json', _json(evidence))
                if (settled_journal is not None and settled_journal.get('result') == 'refreshed'
                        and settled_journal.get('setupBaseline') is not None):
                    refresh._retain_for_cleanup(home, Path(settled_journal['previous']), proof=settled_journal['setupBaseline'])
                unchanged()
                result = owned.remove(['new'], expected_folders={'new': evidence['stage']})
                if result['leftCount'] or os.path.lexists(root / 'new'):
                    raise ValueError('The earlier setup files are still in use or changed. Its operation was kept.')
            unchanged()
            if delete_journal is not None:
                delete_journal()
            if selection is not None:
                delete_selection()
            delete_started()


_NATIVE_INPUTS = frozenset({'schemaVersion', 'action', 'nativeOnly', 'destination', 'delivery',
                          'version', 'revision', 'target', 'channel', 'windowsDesktop',
                          'nativeInstaller', 'operation', 'yes'})
_NATIVE_SAVED = frozenset({'root', 'kind', 'phase', 'desktopSelection', 'nativeState',
                         'nativeOriginalComplete', 'nativePreviousManifest', 'nativePhase'})


def _native_keys(value):
    extra = set()
    if 'nativeInstallerReceipt' in value:
        extra.add('nativeInstallerReceipt')
    if 'shellSelection' in value:
        extra.add('shellSelection')
    return _NATIVE_INPUTS | extra


def _native_request(value, *, saved=False):
    from . import release_channels, windows_consumer_desktop as desktop
    if (not isinstance(value, dict) or set(value) != _native_keys(value) | (_NATIVE_SAVED if saved else set())
            or type(value.get('schemaVersion')) is not int or value['schemaVersion'] != 1
            or value.get('action') != 'install' or value.get('nativeOnly') is not True or value.get('yes') is not True
            or not isinstance(value.get('operation'), str) or not re.fullmatch('[a-f0-9]{32}', value['operation'])
            or not isinstance(value.get('destination'), str) or not Path(value['destination']).is_absolute()
            or value.get('target') != payload.target()):
        raise ValueError('Choose the exact local native app update request.')
    desktop.native_selection(value)
    release_channels.channel(value['channel'])
    if saved and (value['root'] != value['destination'] or value['kind'] != 'consumer'
                  or value['phase'] != 'finish' or value['nativePhase'] not in {'remove', 'copy', 'complete'}):
        raise ValueError('The saved native app update phase changed.')


def _native_stage_name(request):
    return 'temp/online-' + request['operation'] + '-native-stage.json'


def _native_stage_record(root, request, *, raw=None):
    """The original extraction request is retained, never permission to rerun it."""
    if raw is None:
        raw = _raw(root, _native_stage_name(request))
    if raw is None:
        return None, None
    value = json.loads(raw)
    original = {key: request[key] for key in _native_keys(request)}
    if (not isinstance(value, dict) or set(value) != {
            'schemaVersion', 'request', 'nativeState', 'sourceIdentity', 'phase', 'exitCode', 'desktopSelection'}
            or type(value['schemaVersion']) is not int or value['schemaVersion'] != 1
            or value['request'] != original or not isinstance(value['nativeState'], dict)
            or not isinstance(value['sourceIdentity'], list) or len(value['sourceIdentity']) != 5
            or any(type(part) is not int or part < 0 for part in value['sourceIdentity'])
            or value['phase'] not in {'extracting', 'ready', 'failed'}
            or value['exitCode'] is not None and (type(value['exitCode']) is not int
                or not -(2 ** 31) <= value['exitCode'] < 2 ** 32)
            or value['phase'] == 'ready' and (value['exitCode'] != 0
                or not isinstance(value['desktopSelection'], dict))
            or value['phase'] != 'ready' and value['desktopSelection'] is not None):
        raise ValueError('The original native extraction request changed. Its files were kept.')
    return value, raw


def _native_operation_root(home, operation):
    from .windows_files import address
    if not isinstance(operation, str) or not re.fullmatch('[a-f0-9]{32}', operation):
        raise ValueError('Choose the original native update operation.')
    home = address(home)
    root = paths.from_home(home)
    if paths.home(root) != home:
        raise ValueError('The native update belongs to another installation.')
    return root


def _saved_native_stage(root, operation):
    raw = paths.raw(root, 'temp/online-' + operation + '-native-stage.json')
    request = json.loads(raw)['request']
    _native_request(request)
    if request['operation'] != operation or request['destination'] != str(root):
        raise ValueError('The original native update request changed.')
    record, raw = _native_stage_record(root, request, raw=raw)
    return request, record, raw


def _native_update_result(operation, status, **extra):
    messages = {
        'native-ready': 'The desktop update is ready. Amplifier can reopen its windows.',
        'installed': 'The desktop update is installed. The service was kept running.',
        'failed': 'The desktop update could not be prepared. The installed app was kept.',
        'unknown': 'The original desktop update has no confirmed result. Its files were kept.',
        'cancelled': 'The desktop update was cancelled before replacement.',
        'rejected': 'The desktop update request was not confirmed. The installed app was kept.',
    }
    return {'schemaVersion': 1, 'ok': status in {'native-ready', 'installed'}, 'nativeOnly': True,
            'status': status, 'readyToExit': status == 'native-ready', 'operation': {'id': operation},
            'message': messages[status], **extra}


class NativePreparationCancelled(asyncio.CancelledError):
    """This call settled before admitting any native extractor or replacement."""


async def prepare_native_update(home, delivery, channel, operation, *, shell=None):
    """Stage the update owner's captured recipe or shell selection; never resolve another selection."""
    import threading
    from . import release_channels, windows_consumer_desktop as desktop
    from . import windows_launcher_refresh as refresh
    from .windows_files import directory
    from .windows_consumer import _one_at_a_time
    from .consumer_setup_operations import _settled_thread
    root = _native_operation_root(home, operation)
    extraction_admitted, original_stage = False, True
    try:
        delivery = json.loads(_json(delivery))
        recipe = delivery['recipe']
        shell = json.loads(_json(shell)) if shell is not None else None
        native = shell if shell is not None else recipe['native']
        folder = root / 'temp' / ('native-' + operation)
        request = {'schemaVersion': 1, 'action': 'install', 'nativeOnly': True,
                   'destination': str(root), 'delivery': delivery, 'version': recipe['version'],
                   'revision': recipe['revision'], 'target': payload.target(), 'channel': channel,
                   'windowsDesktop': {'directory': str(folder / 'source'),
                                      'sha256': native['manifestSha256']},
                   'nativeInstaller': str(folder / 'installer.exe'), 'operation': operation, 'yes': True,
                   **({'shellSelection': shell} if shell is not None else {})}
        _native_request(request)
        with directory(root, owned_root=root), _one_at_a_time(root), refresh._lock(home):
            record, _ = _native_stage_record(root, request)
            original_stage = record is not None
            if record is None:
                if os.path.lexists(folder):
                    # A previous download may have outlived its caller. The
                    # same operation never starts a second download.
                    return _native_update_result(operation, 'unknown')
                _, current, active = await _native_observe(root, request)
                _native_program(root, current, active)
                previous = desktop.installed_record(root)
                if shell is not None:
                    desktop.shell_release_selection(shell, previous=previous)
                    order = release_channels.compare_shell(shell, installed=desktop._identity(previous))
                    fetcher = release_channels.fetch_shell
                else:
                    desktop.release_selection(recipe, previous=previous)
                    order = release_channels.compare_native(recipe, installed=desktop._identity(previous))
                    fetcher = release_channels.fetch
                if previous is None or order != 'update':
                    raise ValueError('No native update is available for this installation.')
                desktop.verified(root, desktop._identity(previous), contents=False)
                with directory(folder, owned_root=root, create=True):
                    cancelled = threading.Event()
                    await _settled_thread(fetcher, native['installer'],
                                          folder / 'installer.exe', cancelled=cancelled,
                                          on_cancel=cancelled.set)
        extraction_admitted = True
        return await stage_native(request)
    except asyncio.CancelledError:
        # _settled_thread has joined this call's download. No extractor was
        # admitted and no old stage exists: a new explicit attempt is safe.
        if not extraction_admitted and not original_stage:
            raise NativePreparationCancelled from None
        raise
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        # A terminal download/refusal changes no installed files. Preserve a
        # genuinely unfinished extractor as unknown; never retry it here.
        try:
            _, record, raw = _saved_native_stage(root, operation)
        except FileNotFoundError:
            return _native_update_result(operation, 'failed')
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return _native_update_result(operation, 'unknown')
        return _native_update_result(operation, 'failed' if record['phase'] == 'failed' else 'unknown',
                                     requestSha256=hashlib.sha256(raw).hexdigest())


def _native_completion_request(request, record, finish):
    saved = json.loads(finish)
    _native_request(saved, saved=True)
    if ({key: saved[key] for key in _native_keys(saved)} != request
            or saved['nativeState'] != record['nativeState']
            or saved['desktopSelection'] != record['desktopSelection']):
        raise ValueError('The original native finish has no confirmed completion.')
    return saved


def read_native_update_completion(home, operation):
    """A bounded terminal-candidate read, not proof of an installed native app.

    The update owner uses these exact receipt bytes to decide when one full
    observation is needed. Pending extraction/replacement does not inspect the
    host, retained source or installed inventory, and never continues an effect.
    """
    root = _native_operation_root(home, operation)
    try:
        request, record, raw = _saved_native_stage(root, operation)
    except FileNotFoundError:
        return None
    if record['phase'] == 'extracting':
        return None
    finish = _raw(root, 'temp/online-' + operation + '-finish.json')
    if record['phase'] == 'failed':
        if finish is not None:
            raise ValueError('The original native finish has no confirmed completion.')
        status = 'failed'
    else:
        if finish is None:
            return None
        saved = _native_completion_request(request, record, finish)
        if saved['nativePhase'] != 'complete':
            return None
        if _started(root) is not None:
            return None
        status = 'complete'
    # Length and presence framing distinguish every pair of exact private
    # receipt bodies, including an absent finish. No parsed/re-encoded body is
    # substituted for the bytes that the original owner actually wrote.
    fingerprint = hashlib.sha256(b'amplifier-native-update-completion-v1\0')
    fingerprint.update(len(raw).to_bytes(8, 'big'))
    fingerprint.update(raw)
    fingerprint.update(b'\0' if finish is None else b'\1')
    if finish is not None:
        fingerprint.update(len(finish).to_bytes(8, 'big'))
        fingerprint.update(finish)
    return {'status': status, 'requestSha256': hashlib.sha256(raw).hexdigest(),
            'receiptSha256': fingerprint.hexdigest(), 'channel': request['channel'],
            'recipe': request['delivery'].get('recipe')}


def _verify_native_completion(root, request, record, raw, finish):
    from . import windows_consumer_desktop as desktop
    saved = _native_completion_request(request, record, finish)
    if saved['nativePhase'] != 'complete' or _started(root) is not None:
        raise ValueError('The original native finish has no confirmed completion.')
    previous = json.loads(saved['nativeOriginalComplete'])
    completed = {**previous, 'desktop': desktop.completion(saved['desktopSelection'],
        recipe=request['delivery'].get('recipe'), shell=request.get('shellSelection'),
        previous=previous['desktop'])}
    if paths.raw(root, uninstall.COMPLETE) != _json(completed):
        raise ValueError('The installed completion differs from the original native update.')
    desktop.verified(root, saved['desktopSelection'])
    return _native_update_result(request['operation'], 'installed', installationComplete=True,
                                 requestSha256=hashlib.sha256(raw).hexdigest())


def verify_native_update_completion(home, operation):
    """Verify one terminal candidate synchronously, never inspect pending health.

    The update owner runs this inventory work off its event loop after a new
    completion witness. The ordinary observer shares the same installed proof.
    """
    root = _native_operation_root(home, operation)
    try:
        request, record, raw = _saved_native_stage(root, operation)
        if record['phase'] != 'ready':
            return _native_update_result(operation, 'failed' if record['phase'] == 'failed' else 'unknown',
                                         requestSha256=hashlib.sha256(raw).hexdigest())
        finish = _raw(root, 'temp/online-' + operation + '-finish.json')
        if finish is not None:
            return _verify_native_completion(root, request, record, raw, finish)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return _native_update_result(operation, 'unknown')


async def observe_native_update(home, operation):
    """Read the original staging/finish result; never continue or relaunch it."""
    from . import windows_consumer_desktop as desktop
    root = _native_operation_root(home, operation)
    try:
        request, record, raw = _saved_native_stage(root, operation)
        digest = {'requestSha256': hashlib.sha256(raw).hexdigest()}
        if record['phase'] != 'ready':
            return _native_update_result(operation, 'failed' if record['phase'] == 'failed' else 'unknown', **digest)
        finish = _raw(root, 'temp/online-' + operation + '-finish.json')
        if finish is not None:
            return _verify_native_completion(root, request, record, raw, finish)
        # Only pending replacement depends on the same running host. A normal
        # later service restart cannot undo a confirmed installed app receipt.
        state, current, active = await _native_observe(root, request)
        _native_program(root, current, active)
        if state != record['nativeState']:
            raise ValueError('The host changed after native staging.')
        previous = desktop.installed_record(root)
        if (_started(root) is not None or previous is None
                or desktop.native_order(request, previous) != 'update'):
            raise ValueError('The original native update is no longer ready for replacement.')
        native_stage_source(root, request)
        if desktop.native_source(request) != record['desktopSelection']:
            raise ValueError('The retained native update differs from its original selection.')
        return _native_update_result(operation, 'native-ready', **digest)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return _native_update_result(operation, 'unknown')


def apply_native_update_after_exit(home, operation, parent_pid, parent_created, input_stream, output_stream):
    """One local pipe handshake, then actual app exit, replacement and relaunch.

    Binary streams carry only bounded fixed JSON frames. The installed command
    supplies home; the caller supplies no executable, recipe or request path.
    A closed output after COMMIT cannot undo a recorded replacement.
    """
    from . import windows_task_runtime, windows_consumer_desktop as desktop
    from .consumer_bundles import _object
    committed = False

    def emit(value):
        frame = _json(value) + b'\n'
        if len(frame) > 1024:
            raise ValueError('The native update reply exceeds its fixed frame limit.')
        output_stream.write(frame)
        output_stream.flush()

    def terminal(status):
        result = _native_update_result(operation, status)
        frame = {key: result[key] for key in ('schemaVersion', 'ok', 'status', 'message')}
        frame['operation'] = operation
        try:
            emit(frame)
        except (OSError, ValueError):
            pass  # The native caller normally closes these pipes when it exits.
        return frame

    root = _native_operation_root(home, operation)
    try:
        if (type(parent_pid) is not int or not 0 < parent_pid <= 0xFFFFFFFF
                or not isinstance(parent_created, str) or not re.fullmatch('[1-9][0-9]{0,19}', parent_created)
                or int(parent_created) >= 2 ** 64):
            return terminal('rejected')
        request, record, raw = _saved_native_stage(root, operation)
        digest = hashlib.sha256(raw).hexdigest()
        observed = asyncio.run(observe_native_update(home, operation))
        if observed.get('readyToExit') is not True or observed.get('requestSha256') != digest:
            return terminal('unknown')
        previous = desktop.installed(root)
        if previous is None:
            return terminal('rejected')
        desktop.verified(root, previous)
        image = os.path.normcase(str(root / desktop.FOLDER / previous['entrypoint']))
        with windows_task_runtime.process(parent_pid) as parent:
            if (parent is None or parent['pid'] != parent_pid or parent['created'] != parent_created
                    or os.path.normcase(parent['image']) != image or parent['exited']()):
                return terminal('rejected')
            if paths.raw(root, _native_stage_name(request)) != raw:
                return terminal('unknown')
            emit({'schemaVersion': 1, 'status': 'ready', 'operation': operation, 'requestSha256': digest})
            line = input_stream.readline(1025)
            if not line:
                return terminal('cancelled')
            if not isinstance(line, bytes) or len(line) > 1024 or not line.endswith(b'\n'):
                return terminal('rejected')
            commit = json.loads(line.decode('utf-8'), object_pairs_hook=_object)
            if (not isinstance(commit, dict) or type(commit.get('schemaVersion')) is not int
                    or commit != {'schemaVersion': 1, 'action': 'commit', 'operation': operation, 'requestSha256': digest}):
                return terminal('rejected')
            committed = True
            if paths.raw(root, _native_stage_name(request)) != raw:
                return terminal('unknown')
            parent['wait']()
            if not parent['exited']() or paths.raw(root, _native_stage_name(request)) != raw:
                return terminal('unknown')
            result = asyncio.run(_native_run(request))
            if (result.get('status') != 'installed' or result.get('installationComplete') is not True
                    or result.get('hostUnchanged') is not True
                    or result.get('desktop') != record['desktopSelection']):
                return terminal('unknown')
            desktop.verified(root, record['desktopSelection'])
            if not desktop.launch(root):
                return terminal('unknown')
        return terminal('installed')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return terminal('unknown' if committed else 'rejected')


def native_stage_source(root, request):
    """Bind the only source allowed inside the installation to its ready operation."""
    from . import windows_consumer_desktop as desktop, windows_removal as removal
    source = desktop.stage_directory(root, request)
    record, _ = _native_stage_record(root, request)
    if record is None or record['phase'] != 'ready':
        raise ValueError('The original native extraction did not confirm its result. Its files were kept.')
    with removal.folder(source.parent) as owner:
        with owner.child('source', expected=record['sourceIdentity']):
            selected = desktop._identity(record['desktopSelection'])
            if selected != desktop.native_selection(request):
                raise ValueError('The retained native extraction changed.')
    return record


async def _native_extract(installer, source):
    """Keep the caller's exact directory held until this original extractor exits."""
    task = asyncio.create_task(asyncio.to_thread(subprocess.run,
        [str(installer), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/SP-', '/NORESTART', '/NATIVESTAGE=' + str(source)],
        cwd=str(source.parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        env={**os.environ, 'NoDefaultCurrentDirectoryInExePath': '1'}))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            # Cancellation cannot release path protection while Inno still
            # writes. Observe this same process; never launch a replacement.
            if task.done():
                break
    if cancelled:
        # A cancelled caller did not consume a qualified result. Its original
        # extracting record remains unknown even if the child later exited.
        if task.done() and not task.cancelled():
            task.exception()
        raise asyncio.CancelledError
    return result.returncode


async def stage_native(value):
    """Extract one verified native candidate while the current app and host stay open.

    A caller may request app-only exit only on readyToExit=True. Existing failed
    or uncertain requests are observed, not extracted again. This creates no
    setup STARTED marker and never invokes native replacement or full Repair.
    """
    from contextlib import ExitStack
    from .windows_files import address, directory
    from .windows_consumer import _one_at_a_time
    from . import windows_consumer_desktop as desktop, windows_removal as removal
    from . import windows_launcher_refresh as refresh
    _native_request(value)
    value = json.loads(_json(value))  # Capture caller-owned input before any await.
    root = address(value['destination'])
    if str(root) != value['destination']:
        raise ValueError('Choose the canonical installed native app folder.')
    source = desktop.stage_directory(root, value)
    if not isinstance(value['nativeInstaller'], str):
        raise ValueError('Choose the retained native installer.')
    installer = address(value['nativeInstaller'])
    if str(installer) != value['nativeInstaller'] or not installer.is_absolute() or installer.is_relative_to(source):
        raise ValueError('Keep the retained native installer outside its extracted source.')
    home = paths.home(root)
    with directory(root, owned_root=root), _one_at_a_time(root), refresh._lock(home), ExitStack() as inputs:
        record, raw = _native_stage_record(root, value)
        if record is not None and record['phase'] != 'ready':
            return _result(root, 'failed' if record['phase'] == 'failed' else 'unknown',
                'The original native extraction did not finish. Inspect its saved result before another operation.',
                nativeOnly=True, readyToExit=False, requestRetained=True,
                operation={'id': value['operation'], 'root': str(root), 'phase': 'native-stage'},
                requestSha256=hashlib.sha256(raw).hexdigest())
        inputs.enter_context(directory(installer.parent, owned_root=installer.parent))
        if _raw(root, 'temp/online-' + value['operation'] + '-finish.json') is not None:
            raise ValueError('Inspect the original native finish result before staging more files.')
        state, current, active = await _native_observe(root, value)
        _native_program(root, current, active)
        previous_record = desktop.installed_record(root)
        previous = desktop._identity(previous_record)
        if previous is None or desktop.native_order(value, previous_record) != 'update':
            raise ValueError('Choose an update for this installation’s existing native app.')
        await asyncio.to_thread(desktop.verified, root, previous)
        await asyncio.to_thread(desktop.verify_native_installer, value)
        if record is not None:
            if record['nativeState'] != state:
                raise ValueError('The host changed after native extraction. Its original request was kept.')
            native_stage_source(root, value)
            if await asyncio.to_thread(desktop.native_source, value) != record['desktopSelection']:
                raise ValueError('The retained native extraction differs from the selected release.')
        else:
            if os.path.lexists(source):
                raise ValueError('Native extraction needs a new source folder. Existing files were kept.')
            with directory(source.parent, owned_root=root, create=True):
                with removal.folder(source.parent) as parent:
                    # A downloader may already own the exact retained EXE here.
                    allowed = [installer.name] if installer.parent == source.parent else []
                    if parent.names() != sorted(allowed):
                        raise ValueError('The native extraction folder contains other files. They were kept.')
                    with directory(source, owned_root=root, create=True):
                        pass
                    identity = parent.identity('source')
                    with parent.child('source', expected=identity) as held:
                        if held.names():
                            raise ValueError('Native extraction needs an empty source folder.')
                        record = {'schemaVersion': 1, 'request': value, 'nativeState': state,
                                  'sourceIdentity': identity, 'phase': 'extracting',
                                  'exitCode': None, 'desktopSelection': None}
                        if len(_json(record)) > paths.LIMIT:
                            raise ValueError('The native extraction request exceeds its private record limit.')
                        _write(root, _native_stage_name(value), record)
                        raw = _json(record)
                        code = await _native_extract(installer, source)
                        try:
                            if code != 0:
                                raise ValueError('The original native extractor did not finish. Its files were kept.')
                            selected = await asyncio.to_thread(desktop.native_source, value)
                            if (await _native_observe(root, value))[0] != state:
                                raise ValueError('The host changed during native extraction. Its files were kept.')
                        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                            _write(root, _native_stage_name(value), {**record, 'phase': 'failed', 'exitCode': code}, previous=raw)
                            raise
                        record = {**record, 'phase': 'ready', 'exitCode': 0, 'desktopSelection': selected}
                        _write(root, _native_stage_name(value), record, previous=raw)
                        raw = _json(record)
        if _native_snapshot(root, value)[0] != state:
            raise ValueError('The host changed before native extraction was acknowledged.')
        return _result(root, 'native-ready', 'The native update is ready. The current app and host were kept running.',
            nativeOnly=True, readyToExit=True, desktop=record['desktopSelection'], hostUnchanged=True,
            hostRun=state['run'], stage={'directory': str(source), 'identity': record['sourceIdentity']},
            operation={'id': value['operation'], 'root': str(root), 'phase': 'native-stage'},
            requestSha256=hashlib.sha256(raw).hexdigest(), requestRetained=True)


def _native_program(root, current, active):
    from . import application_generations as generations
    prefix = Path(active['prefix'] if active else current['bootstrap']).resolve()
    if Path(sys.prefix).resolve() != prefix or not Path(__file__).resolve().is_relative_to(prefix):
        raise ValueError('Run native maintenance with this installation’s selected application.')
    return generations.executable(active) if active else payload.runtime(root).python


def _native_snapshot(root, request):
    from . import application_generations as generations, windows_service as service
    from . import windows_launcher_refresh as refresh, release_channels, windows_consumer_desktop as desktop
    from .release_channel_settings import read_saved
    home = paths.home(root)
    current = payload.record(home)
    active = generations.active(home)
    if active is not None and active['bootstrap'] != current['installation']:
        raise ValueError('The selected host belongs to another installation.')
    selected = active or current
    delivery = selected.get('consumerBundle') or selected.get('delivery') or {}
    if request['delivery'].get('kind') == 'composed':
        before = delivery.get('recipe')
        same_host = before is not None and release_channels.compare(
            request['delivery']['recipe'], version=selected['version'], installed_recipe=before) == 'current'
    else:
        # Complete media retains its original archive and manifest identities,
        # not a reconstructed public recipe. The private qualification binds
        # this exact delivery to the installed application and runtime.
        same_host = delivery == request['delivery']
    if not same_host or any(selected[key] != request[key] for key in ('version', 'revision')):
        raise ValueError('Native-only maintenance cannot replace or downgrade the host selection.')
    chosen = read_saved(home) or release_channels.DEFAULT
    if chosen != request['channel']:
        raise ValueError('The installed update channel changed.')
    desktop.native_order(request, desktop.installed_record(root))
    owner = refresh.TaskService(home)
    observed, spec = service._read(home)
    run = owner.run()
    pending = refresh.read_json(home, refresh.REQUEST)
    if (spec != owner.spec or owner.launcher != payload.prefix(root) or run is None
            or observed.get('state') != 4 or observed.get('instances') != 1
            or owner.handoff_in_flight() or uninstall.unfinished(root)
            or refresh.unfinished(home) is not None
            or pending is not None and pending.get('status') != 'closed'
            or os.path.lexists(root / 'new') or _raw(root, 'new.json') is not None):
        raise ValueError('The running local host or another maintenance operation needs attention first.')
    pointer = generations.binding_bytes(home)
    state = {'home': str(home), 'run': run, 'taskSha256': hashlib.sha256(observed['xml'].encode()).hexdigest(),
             'channel': chosen, 'pointerSha256': hashlib.sha256(pointer).hexdigest() if pointer is not None else None,
             'files': {name: hashlib.sha256(paths.raw(root, name)).hexdigest()
                       for name in (payload.RECEIPT, payload.QUALIFICATION)}}
    return state, current, active


async def _native_observe(root, request):
    from . import installation_health
    before, current, active = _native_snapshot(root, request)
    health = await installation_health.status(Path(before['home']), expected={
        key: request[key] for key in ('version', 'revision')})
    if (health.get('ok') is not True or health.get('processVerified') is not True
            or any(health.get(key) != before['run'][key] for key in ('pid', 'created'))
            or _native_snapshot(root, request)[0] != before):
        raise ValueError('The unchanged local host did not confirm its private authenticated health.')
    return before, current, active


def _native_started(root, request):
    return {'schema': 1, 'kind': 'online-setup', 'id': request['operation'], 'root': str(root),
            'selection': request['delivery'], 'phase': 'native'}


async def _native_run(value):
    from .windows_files import address, directory
    from .windows_consumer import _one_at_a_time
    from . import windows_consumer_desktop as desktop, windows_launcher_refresh as refresh
    _native_request(value)
    root = address(value['destination'])
    if str(root) != value['destination']:
        raise ValueError('Choose the canonical installed native app folder.')
    home = paths.home(root)
    name = 'temp/online-' + value['operation'] + '-finish.json'
    with directory(root, owned_root=root), _one_at_a_time(root), refresh._lock(home):
        started = _started(root)
        if started is not None:
            return _interrupted(root, started)  # Never submit a second operation after a lost result.
        if _raw(root, name) is not None:
            return _result(root, 'unknown', 'Check the original native update finish result.', nativeOnly=True,
                           operation={'id': value['operation'], 'root': str(root), 'phase': 'finish'})
        state, current, active = await _native_observe(root, value)
        python = _native_program(root, current, active)
        staged = desktop.source_location(root, value)
        if staged is not None and staged['nativeState'] != state:
            raise ValueError('The host changed after native extraction. Its original request was kept.')
        previous_record = desktop.installed_record(root)
        previous = desktop._identity(previous_record)
        if previous is None:
            raise ValueError('This installation has no owned native app to update.')
        selected = desktop.native_source(value)
        order = desktop.native_order(value, previous_record)
        if order == 'ahead':
            raise ValueError('The installed native app is newer than the selected release.')
        desktop.verified(root, previous)
        if order == 'current':
            return _result(root, 'current', 'The native app is already current.', nativeOnly=True, desktop=previous)
        if desktop.prepare(root, value) != selected:
            raise ValueError('The selected native app changed before maintenance.')
        complete = paths.raw(root, uninstall.COMPLETE)
        if json.loads(complete).get('packaged') is not True:
            raise ValueError('The native app has no completed packaged installation.')
        raw = paths.raw(root, desktop.FOLDER + '/' + desktop.MANIFEST)
        if desktop.selection(raw, desktop.inventory(raw, value['target'])) != previous:
            raise ValueError('The original native app inventory changed.')
        request = {**value, 'root': str(root), 'kind': 'consumer', 'phase': 'finish',
                   'desktopSelection': selected, 'nativeState': state, 'nativeOriginalComplete': complete.decode(),
                   'nativePreviousManifest': raw.decode(), 'nativePhase': 'remove'}
        if len(_json(request)) > paths.LIMIT:
            raise ValueError('The native maintenance request exceeds its private record limit.')
        if _native_snapshot(root, request)[0] != state or paths.raw(root, uninstall.COMPLETE) != complete:
            raise ValueError('The installation changed before native maintenance.')
        _write(root, uninstall.STARTED, _native_started(root, request))
    return await _child(root, python, request, 'finish')


async def _native_finish(request_path):
    from .windows_files import address, directory
    from .windows_consumer import _one_at_a_time
    from . import windows_consumer_desktop as desktop, windows_launcher_refresh as refresh
    request_path = Path(request_path)
    root = address(request_path.parent.parent)
    home = paths.home(root)
    with _one_at_a_time(root), refresh._lock(home), directory(root, owned_root=root):
        raw = paths.raw(root, request_path.relative_to(root))
        request = json.loads(raw)
        _native_request(request, saved=True)
        if (request['root'] != str(root)
                or request_path != root / 'temp' / ('online-' + request['operation'] + '-finish.json')):
            raise ValueError('Choose the original native update finish request.')
        started = _started(root)
        expected = _native_started(root, request)
        if started != expected and not (started is None and request['nativePhase'] == 'complete'):
            raise ValueError('The original native update operation changed.')
        state, current, active = await _native_observe(root, request)
        _native_program(root, current, active)
        if state != request['nativeState'] or desktop.native_source(request) != request['desktopSelection']:
            raise ValueError('The saved host or native selection changed. Its update was kept.')
        staged = desktop.source_location(root, request)
        if staged is not None and staged['nativeState'] != state:
            raise ValueError('The host changed after native extraction. Its original request was kept.')
        original = request['nativeOriginalComplete'].encode()
        previous = json.loads(original)
        completed_desktop = desktop.completion(request['desktopSelection'],
            recipe=request['delivery'].get('recipe'), shell=request.get('shellSelection'),
            previous=previous['desktop'])
        completed = _json({**previous, 'desktop': completed_desktop})
        current_complete = paths.raw(root, uninstall.COMPLETE)
        if (current_complete not in (original, completed)
                or request['nativePhase'] == 'remove' and current_complete != original
                or request['nativePhase'] == 'complete' and current_complete != completed):
            raise ValueError('The setup completion record changed outside its native update.')
        def advance(phase):
            nonlocal request, raw
            changed = {**request, 'nativePhase': phase}
            _write(root, request_path.relative_to(root), changed, previous=raw)
            request, raw = changed, _json(changed)
        if request['nativePhase'] == 'remove':
            desktop.remove_previous(root, request['nativePreviousManifest'].encode(), desktop._identity(previous['desktop']))
            advance('copy')  # Only an absent old folder authorizes the new-only copy inventory.
        if request['nativePhase'] == 'copy':
            if _native_snapshot(root, request)[0] != state or _started(root) != expected:
                raise ValueError('The installation changed before native copy.')
            desktop.install(root, request, pending=request['desktopSelection'])
            if (await _native_observe(root, request))[0] != state:
                raise ValueError('The host changed during native replacement. Check the saved result.')
            if paths.raw(root, uninstall.COMPLETE) == original:
                upgrade._set(root, uninstall.COMPLETE, original, completed)
            elif paths.raw(root, uninstall.COMPLETE) != completed:
                raise ValueError('The setup completion record changed during native replacement.')
            advance('complete')
        desktop.verified(root, request['desktopSelection'])
        if _started(root) is not None:
            upgrade._set(root, uninstall.STARTED, _json(expected), None)
        return _result(root, 'installed', 'The native app was updated. Its host was kept running.',
                       nativeOnly=True, desktop=request['desktopSelection'], hostUnchanged=True,
                       **({'releaseSelection': completed_desktop['releaseSelection']}
                          if 'releaseSelection' in completed_desktop else {}),
                       hostRun=state['run'], operation={'id': request['operation'], 'root': str(root), 'phase': 'finish'},
                       requestSha256=hashlib.sha256(raw).hexdigest(), requestRetained=True, installationComplete=True)


async def _effect(request):
    from .windows_files import address
    root = address(request['root'])
    if request.get('nativeOnly') is True:
        return await _native_finish(root / 'temp' / ('online-' + request['operation'] + '-finish.json'))
    def admission():
        started = _started(root)
        if started is None or started['id'] != request['operation'] or started['selection'] != request['delivery']:
            raise ValueError('The setup operation changed; no effect was repeated.')
    admission()
    phase = request['phase']
    if phase == 'fresh':
        payload.installation(root)
        return await _finish(root, request, fresh=True)
    if phase == 'maintenance':
        result = await upgrade.maintain(root, root / 'new.json', root / 'new', stop=True, admission=admission)
        if result.get('stopped') is not True:
            return _result(root, 'unknown', 'The previous service did not confirm it stopped.')
        result = await upgrade.maintain(root, root / 'new.json', root / 'new', admission=admission)
        if result.get('result') != 'refreshed' and result.get('state') != 'refreshed' and result.get('committed') is not True:
            return _result(root, 'unknown', 'Setup did not confirm the program replacement.', maintenance=result)
        return _result(root, 'installed', 'The program was replaced and remains stopped.')
    if phase == 'legacy':
        from . import windows_service as service
        await asyncio.to_thread(service.command, 'stop', root / 'app', timeout=180)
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
    from .consumer_online_setup import confirmation, require_confirmation, plan_result, private_folder_consent
    if 'nativeOnly' in value:
        return await _native_run(value)
    bound = value.get('confirmPlan') is True
    if bound:
        found, authority = await asyncio.to_thread(_bound_discovery, value['destination'])
    else:
        found, authority = await asyncio.to_thread(discover, value['destination']), None
    if 'privateFolderConsent' in value:
        private_folder_consent(value, found)
    if value['action'] == 'plan':
        current = (_current(found) if found.get('kind') in {'consumer', 'legacy', 'script'}
                   and found.get('status') not in {'unknown', 'waiting'} else None)
        return plan_result(value, found, authority, current)
    if value['action'] == 'discover' or found.get('status') in {'unknown', 'waiting'}:
        return found
    if bound:
        require_confirmation(value, found, authority)
        # This is the explicit action shown by the canonical plan, not another
        # native prompt or an implicit repeat of an unknown operation.
        offered = plan_result(value, found, authority, _current(found))
        if not offered['plan']['canConfirm']:
            return found
        if offered['plan']['action'] == 'repair':
            value = {**value, 'repair': True}
            value['confirmation'] = confirmation(value, found, authority)
    if not value.get('yes'):
        return {**found, 'status': 'confirmation-required', 'message': 'Set up Amplifier and keep your chats and settings?'}
    if found.get('status') == 'repair-available' and not value.get('repair'):
        return {**found, 'status': 'confirmation-required', 'message': 'Choose Repair to check the earlier setup and keep your chats.'}
    if value.get('adoptExisting') and found['kind'] == 'fresh':
        raise ValueError('No existing Amplifier installation was found.')
    source, delivery, manifest = _verified(value)
    root = Path(found['root'])
    if (value.get('repair') and found.get('kind') == 'consumer'
            and (found.get('operation') or {}).get('phase') != 'finish'):
        reconciled = await asyncio.to_thread(
            _reconcile_stopped_repair_artifacts, root, Path(found['home']),
            confirmed=value if bound else None,
            before_found=found,
            before_authority=authority,
            check_order=lambda: _not_older(discover(value['destination']), delivery, value['version']),
        )
        if reconciled['changed']:
            if bound:
                found, authority, value = (
                    reconciled['found'], reconciled['authority'], reconciled['confirmed']
                )
            else:
                found = await asyncio.to_thread(discover, value['destination'])
    if found.get('status') == 'repair-available':
        if found['operation'].get('phase') == 'finish':
            incoming = value.get('windowsDesktop')
            if incoming is None:
                raise ValueError('Use the same native Amplifier installer to finish this setup.')
            _not_older(found, delivery, value['version'])
            saved = root / 'temp' / ('online-' + found['operation']['id'] + '-finish.json')
            await asyncio.to_thread(continue_finish, saved, pending_desktop=incoming,
                                    **({'confirmed': value} if bound else {}))
            # The former app may contain the finish defect. This explicit
            # Repair still installs its newly selected app through the normal
            # maintenance path before reporting success. Never replay Start.
            value = {**value, 'startup': False}
        else:
            await _retire_preparation(root, found['operation'], **({'confirmed': value} if bound else {}))
        original_home = found.get('home')
        if bound:
            found, authority = await asyncio.to_thread(_bound_discovery, value['destination'])
            value = {**value, 'selection': found['selection']}
            value['confirmation'] = confirmation(value, found, authority)
        else:
            found = await asyncio.to_thread(discover, value['destination'])
        if found.get('home') != original_home or found.get('kind') != 'consumer' or found.get('status') != 'installed' or found['root'] != str(root):
            raise ValueError('The current installation changed while its earlier setup was settled.')
    operation = uuid.uuid4().hex
    request = {**value, 'root': str(root), 'kind': found['kind'], 'operation': operation}
    # Preserve a deliberately stopped existing installation unless explicitly
    # requested otherwise; fresh setup starts normally.
    if 'startup' not in request and found['kind'] != 'fresh':
        from . import windows_service as service
        observed, _ = service._read(Path(found['home']))
        request['startup'] = observed.get('state') == 4 and observed.get('instances') == 1
    if bound:
        _require_bound(value)
    reserved = authority['root'] if bound and not authority['root']['present'] else None
    with directory(root, owned_root=root, create=True), _one_at_a_time(root):
        if bound:
            current, current_authority = _bound_discovery(value['destination'], reserved=reserved)
            require_confirmation(value, current, current_authority)
        else:
            current = discover(value['destination'])
        if current != found:
            raise ValueError('The installation changed while setup was preparing. Check it again.')
        _not_older(found, delivery, value['version'])
        if found['kind'] == 'consumer':
            from . import windows_launcher_refresh as refresh
            # Refuse known caller ancestry problems before closing any running app,
            # creating STARTED, or staging thousands of files. Maintenance rechecks this.
            refresh._outside(refresh.TaskService(Path(found['home'])))
        from . import windows_consumer_desktop as desktop
        if os.name == 'nt' and request.get('windowsDesktop') is not None:
            try:
                request['desktopSelection'] = desktop.prepare(root, request)
            except ValueError as error:
                if 'Quit Amplifier' not in str(error) or not desktop.close_running(root):
                    raise
                request['desktopSelection'] = desktop.prepare(root, request)
        else:
            request['desktopSelection'] = desktop.prepare(root, request)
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


def continue_finish(request_path, *, pending_desktop=None, confirmed=None):
    """Explicitly finish a proven replacement, without replaying it or starting it.

    A newer adapter can validate the installed payload independently. The private
    pending-desktop path belongs to an explicit Repair that then installs its
    selected app; the public CLI still requires the completed payload record.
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
    if json.loads(paths.raw(root, request_path.relative_to(root))).get('nativeOnly') is True:
        if pending_desktop is not None or confirmed is not None:
            raise ValueError('Continue the original native update without another Setup selection.')
        return asyncio.run(_native_finish(request_path))
    home = paths.home(root)
    with _one_at_a_time(root), refresh._lock(home), ExitStack() as pins:
        _require_bound(confirmed)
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
        if json.loads(started_raw) != started:
            raise ValueError('The saved setup has no matching completed payload; its records were kept.')
        if pending_desktop is not None:
            saved_request, saved_raw = _desktop_finish(root, started)
            if saved_request != request or saved_raw != raw:
                raise ValueError('The saved native finish request changed.')
            from . import windows_consumer_desktop as desktop
            selected, _, _ = desktop.source_info(pending_desktop['directory'], pending_desktop['sha256'], request['target'])
            if selected != request['desktopSelection']:
                raise ValueError('Use the exact native app selected by the earlier setup.')
            request = {**request, 'windowsDesktop': pending_desktop}
        elif json.loads(complete_raw) != _complete(request, root=root):
            raise ValueError('The saved setup has no matching completed payload; its records were kept.')
        remove_started = pins.enter_context(root_pin.removal_private(
            uninstall.STARTED, hashlib.sha256(started_raw).hexdigest()))
        remove_request = pins.enter_context(temporary.removal_private(
            request_path.name, hashlib.sha256(raw).hexdigest()))
        # Completed finish keeps its old record pinned. A native finish that
        # failed before completion instead replaces it through _write's exact
        # previous-byte check, while the setup/refresh locks stay held.
        if json.loads(complete_raw) == _complete(request, root=root):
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
            raw_journal = services.read_private(refresh.JOURNAL, limit=1024 * 1024)
        except FileNotFoundError:
            pass
        else:
            if not _completed_non_setup_journal(raw_journal):
                raise ValueError('An installation operation still needs its saved result checked.')
        refresh_request = refresh.read_json(home, refresh.REQUEST)
        if refresh_request is not None and refresh_request.get('status') != 'closed':
            raise ValueError('A launcher request still needs its saved result checked.')
        if (uninstall.unfinished(root) or os.path.lexists(root / 'new')
                or _raw(root, 'new.json') is not None or generations.active(home) is not None):
            raise ValueError('Another installation selection is present; no finish was repeated.')
        owner = refresh.TaskService(home)
        stopped_xml = None
        if pending_desktop is not None:
            observed, spec = upgrade._stopped(root, home=home)
            if spec != owner.spec:
                raise ValueError('The exact installed task changed before finishing setup.')
            stopped_xml = observed['xml']
        def stopped():
            observed, spec = (upgrade._stopped(root, stopped_xml, home=home)
                              if pending_desktop is not None else service._read(home))
            if (spec != owner.spec or owner.launcher != payload.prefix(root)
                    or observed.get('state') != 3 or observed.get('instances') != 0
                    or owner.handoff_in_flight()):
                raise ValueError('The exact installed task must remain stopped before finishing setup.')
        stopped()
        if pending_desktop is not None:
            from .application_retention import process_references
            from .reset import repair_lock
            pins.enter_context(repair_lock(home))
            if process_references([str(root / 'host'), *_home_process_references(home), str(root / desktop.FOLDER)]):
                raise ValueError('The installation is still in use. Keep its saved setup until it has stopped.')
            stopped()
        if _raw(root, uninstall.COMPLETE) != complete_raw:
            raise ValueError('The setup completion record changed before finishing.')
        _require_bound(confirmed)
        _finish_entries(root, request, pending_desktop=request['desktopSelection'] if pending_desktop is not None else None)
        stopped()
        remove_started()
        retained = pending_desktop is not None
        if not retained:
            try:
                remove_request()
            except OSError:
                retained = True  # A retained request grants no authority after its operation settled.
    return _result(root, 'installed', 'Setup is complete. Amplifier remains stopped.',
                   home=str(home), installationComplete=True, continued=True, requestRetained=retained)


def _retain_failure(request_path, error):
    """Keep closed facts and separate local-only command details for this failure."""
    from .windows_files import address, directory
    from .update_diagnostics import command_attempts, exception_facts, probe_record, PROBE_PREFIX
    match = re.fullmatch(r'online-([a-f0-9]{32})-(fresh|legacy|maintenance|finish)\.json', request_path.name)
    if request_path.parent.name != 'temp' or match is None:
        return
    root = address(request_path.parent.parent)
    with directory(root / 'temp', owned_root=root) as owned:
        raw = owned.read_private(request_path.name, limit=1024 * 1024)
        request = json.loads(raw)
        operation, phase = match.groups()
        if (not isinstance(request, dict) or request.get('operation') != operation
                or request.get('phase') != phase or request.get('root') != str(root)):
            return
        detail = getattr(error, 'diagnostic_facts', {})
        detail = detail if isinstance(detail, dict) else {}
        safe = command_attempts([detail])
        facts = safe[0] if safe else {}
        attempts = command_attempts(detail.get('commandAttempts'))
        if attempts:
            facts['commandAttempts'] = attempts
        if isinstance(detail.get('probe'), dict):
            probe = probe_record(PROBE_PREFIX + json.dumps(detail['probe']))
            if probe:
                facts['probe'] = probe
        value = {'schemaVersion': 1, 'operation': operation, 'phase': phase,
                 'status': 'unknown', 'requestSha256': hashlib.sha256(raw).hexdigest(),
                 'error': exception_facts(error), 'facts': facts}
        # Never replace a retained failure with a later attempt or include raw
        # stdout/stderr, command arguments, environment or exception messages.
        owned.publish_private(request_path.stem + '-failure.json', _json(value))
        # Reuse the command owner's bounded redaction. These explanations stay
        # separate from closed facts and must never enter app state or exports.
        from .update_command_details import private_command_attempts
        attempts = private_command_attempts(error)
        if attempts:
            owned.publish_private(request_path.stem + '-command-details.json', _json({
                'schemaVersion': 1, 'operation': operation, 'phase': phase,
                'requestSha256': value['requestSha256'],
                'privacy': 'LOCAL ONLY. Redaction is best effort. Review before sharing.',
                'commandAttempts': attempts}))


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
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        try:
            _retain_failure(args.request, error)
        except Exception:
            pass  # Optional diagnostics must not replace the original failure.
        from .update_diagnostics import exception_facts
        facts = exception_facts(error)
        message = (
            'Setup did not finish in time. Check the saved operation before trying again.'
            if isinstance(error, subprocess.TimeoutExpired) else
            'Setup could not finish its helper step. Check the saved operation before trying again.'
            if isinstance(error, subprocess.SubprocessError) else
            str(error)
        )
        result = {'schemaVersion': 1, 'ok': False, 'status': 'unknown',
                  'message': message}
        if facts.get('errorType'):
            result['errorType'] = facts['errorType']
        if facts.get('osError'):
            result['osError'] = facts['osError']
        if facts.get('failureLocation'):
            result['failureLocation'] = facts['failureLocation']
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get('ok') is False else 0


if __name__ == '__main__':
    raise SystemExit(main())
