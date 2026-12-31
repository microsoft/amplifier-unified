"""Named clean-start participants of the existing in-app Reset operation.

This is not a configuration-tree delete or a new recovery executor. All effects
use the existing reset lease/journal and the named settings and access owners.
Preimages live only in memory; the retained outcome contains no credentials.
"""
import copy
from contextlib import contextmanager, ExitStack
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import uuid

LIMIT = 1024 * 1024
RESULT_PATH = '/api/maintenance/reset-result/'
CHANGES = ['Global appearance, suggested messages, voice and new-chat bundle defaults', 'Notification settings and delivery credentials',
    'Global AI connections and model defaults', 'Saved API keys and local provider sign-ins in the named Amplifier home',
    'Inactive tool connections and their local sign-ins', 'Paired-device access and pending pairing grants',
    'Local installation-link access', 'Browser sign-ins and the saved app sign-in key']
RETAINED = ['Installed software, service and TLS identity', 'Chats, history, drafts, queues and per-chat choices',
    'Workspaces and their settings', 'Update choices and release channel',
    'This browser appearance and saved looks', 'External environment, CLI and provider-account credentials',
    'Operating-system permissions and native Keychain credentials', 'Existing backups and prior recovery records']


class CleanStartUnchanged(ValueError):
    """Refused before the first participant effect."""


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _private_file(path, root):
    """Keep the reset owner's nofollow directory chain open through its effect.

    As in reset_retention.remove_member, reads and unlink use the opened parent,
    not an absolute pathname after an ownership check. Missing directories stay
    absent; preview must not create access records or their parents.
    """
    path, root = Path(path), Path(root)
    if (not path.is_absolute() or not root.is_absolute() or '..' in path.parts
            or '..' in root.parts or path == root or not path.is_relative_to(root)):
        raise ValueError('Reset cannot inspect an unowned credential file.')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as stack:
        fd = os.open(path.anchor, flags)
        stack.callback(os.close, fd)
        chain, parents, missing = [], [], False
        current = Path(path.anchor)
        for part in path.parent.parts[1:]:
            current /= part
            parent_fd = fd
            if not missing:
                try:
                    fd = os.open(part, flags, dir_fd=parent_fd)
                except FileNotFoundError:
                    missing = True
                    chain.append((parent_fd, part, None))
                else:
                    stack.callback(os.close, fd)
                    info = os.fstat(fd)
                    stamp = (info.st_dev, info.st_ino, info.st_uid, info.st_mode)
                    chain.append((parent_fd, part, stamp))
            if current == root or current.is_relative_to(root):
                if not missing and (info.st_uid != os.getuid() or info.st_mode & 0o022):
                    raise ValueError('Reset needs the unchanged account-owned settings folders.')
                parents.append((str(current), None if missing else stamp))

        def require_parents():
            for parent_fd, name, stamp in chain:
                try:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    if stamp is None:
                        continue
                    raise ValueError('A selected settings folder changed.') from None
                if stamp != (info.st_dev, info.st_ino, info.st_uid, info.st_mode):
                    raise ValueError('A selected settings folder changed.')

        absent = {'parents': parents, 'identity': None, 'content': None}
        if missing:
            require_parents()
            yield absent, None, require_parents
            return
        try:
            file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        except FileNotFoundError:
            require_parents()
            yield absent, fd, require_parents
            return
        stream = stack.enter_context(os.fdopen(file_fd, 'rb'))
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > LIMIT):
            raise ValueError('Reset requires a private, bounded settings file.')
        content = stream.read(LIMIT + 1)
        identity = _file_identity(info)
        if (len(content) != info.st_size or _file_identity(os.fstat(file_fd)) != identity
                or _file_identity(os.stat(path.name, dir_fd=fd, follow_symlinks=False)) != identity):
            raise ValueError('Settings changed while Reset was reading them.')
        require_parents()
        yield {'parents': parents, 'identity': identity, 'content': content}, fd, require_parents


def private_snapshot(path, root):
    """Exact bounded preimage, including absent files and private parent identity."""
    if os.name == 'nt':
        from . import windows_files
        with windows_files.private_snapshot(path, owned_root=root, limit=LIMIT) as (snapshot, _pinned):
            return snapshot
    with _private_file(path, root) as (snapshot, _parent, _check):
        return snapshot


def require_snapshot(path, root, expected):
    if private_snapshot(path, root) != expected:
        raise ValueError('A selected setting or credential changed. Preview Start fresh again.')


def forget_file(path, root, expected):
    if os.name == 'nt':
        from . import windows_files
        with windows_files.private_snapshot(path, owned_root=root, limit=LIMIT) as (snapshot, pinned):
            if snapshot != expected:
                raise ValueError('A selected setting or credential changed. Preview Start fresh again.')
            if expected['content'] is not None:
                with pinned.removal_private(Path(path).name, hashlib.sha256(expected['content']).hexdigest(),
                                            expected_identity=expected['identity']) as remove:
                    if pinned.identity() != expected['parents']:
                        raise ValueError('A selected settings folder changed before removal.')
                    remove()
                pinned.flush()
        return
    with _private_file(path, root) as (snapshot, parent, require_parents):
        if snapshot != expected:
            raise ValueError('A selected setting or credential changed. Preview Start fresh again.')
        if expected['content'] is not None:
            require_parents()
            if _file_identity(os.stat(Path(path).name, dir_fd=parent, follow_symlinks=False)) != expected['identity']:
                raise ValueError('A selected credential changed before removal.')
            os.unlink(Path(path).name, dir_fd=parent)
            os.fsync(parent)
            require_parents()  # A moved root cannot be reported as fully reset.


_MANAGED_SETTINGS_BACKUPS = frozenset({
    'settings.yaml.bak.1',
    'settings.yaml.bak.2',
    'settings.yaml.bak.3',
})


def _is_managed_settings_backup(name: str) -> bool:
    """Match only Unified's rotating backup slots and orphaned staging temps."""
    return name in _MANAGED_SETTINGS_BACKUPS or name.startswith('.settings.yaml.bak.1-')


def _forget_windows_settings_backups(root):
    from . import windows_files
    try:
        with windows_files.directory(root, owned_root=root, create=False) as pinned:
            for entry in tuple(root.iterdir()):
                if not _is_managed_settings_backup(entry.name):
                    continue
                try:
                    info = entry.lstat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                with windows_files.private_snapshot(entry, owned_root=root, limit=LIMIT) as (snapshot, _):
                    if snapshot['content'] is not None:
                        with pinned.removal_private(
                            entry.name,
                            hashlib.sha256(snapshot['content']).hexdigest(),
                            expected_identity=snapshot['identity'],
                        ) as remove:
                            remove()
            pinned.flush()
    except FileNotFoundError:
        return


def _forget_posix_settings_backups(root):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(root, flags)
    except FileNotFoundError:
        return
    try:
        dir_info = os.fstat(fd)
        if dir_info.st_uid != os.getuid() or dir_info.st_mode & 0o022:
            raise ValueError('Reset needs the unchanged account-owned settings folders.')
        removed = False
        for name in sorted(os.listdir(fd)):
            if not _is_managed_settings_backup(name):
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                continue
            os.unlink(name, dir_fd=fd)
            removed = True
        if removed:
            os.fsync(fd)
    finally:
        os.close(fd)


def forget_settings_backups(root):
    """Remove Unified's managed settings.yaml.bak.1..3 copies and staging temps on Start fresh."""
    root = Path(root)
    if not root.is_dir():
        return
    if os.name == 'nt':
        _forget_windows_settings_backups(root)
    else:
        _forget_posix_settings_backups(root)


def _owner(service, source):
    from .recovery import _preference_reset_owner
    owner = _preference_reset_owner(service, source)
    if (owner[1] not in {'ui', 'user'} or owner[2] is not None
            or not isinstance(owner[0], str) or owner[0] not in service.clients.records):
        raise CleanStartUnchanged('Start fresh requires a direct choice in this client.')
    return owner


def _idle(manager, *, retiring=False):
    service = manager.service
    if service.closed:
        raise CleanStartUnchanged('The app is closing. Nothing was reset.')
    # Saved idle/Cancel state is not permission to stop a worker or replay input.
    for row in service.state.get('sessions', []):
        if not manager.configuration_idle(row):
            raise CleanStartUnchanged('Finish active work and configuration changes before Start fresh.')
    updates = service.state.get('updates', {})
    if (service.update_manager and ((not retiring and service.update_manager.busy()) or service.update_manager.lock.locked())
            or updates.get('pendingApp') or updates.get('pendingRelease')
            or updates.get('phase') in {'checking', 'staging', 'validating', 'activating', 'awaiting_restart'}):
        raise CleanStartUnchanged('Finish the current update before Start fresh.')
    for setup in [manager.setup_manager, manager.global_setup_manager, *manager.workspace_setup_managers.values()]:
        if setup and any(row.get('task') and not row['task'].done() for row in setup.logins.values()):
            raise CleanStartUnchanged('Finish or cancel the current sign-in before Start fresh.')
    if (manager.catalog_refresh_task and not manager.catalog_refresh_task.done()
            or any(not task.done() for task in manager.provider_catalog.pending.values())
            or any(not task.done() for task in manager.pending_config_tasks.values())
            or any(row.get('phase') in {'working', 'queued'}
                   for row in service.state.get('setup', {}).get('operations', {}).values())):
        raise CleanStartUnchanged('Finish connection checks and settings operations before Start fresh.')
    pending = getattr(service.runtime, 'has_pending_operations', None)
    if not retiring and pending is not None and (not callable(pending) or pending() is not False):
        raise CleanStartUnchanged('Finish pending runtime operations before Start fresh.')


def _runtime_owners(service):
    workers = getattr(service.runtime, 'workers', {})
    if not isinstance(workers, dict) or len(workers) > 100:
        raise CleanStartUnchanged('The current runtime owners could not be verified.')
    result = {}
    for identity, row in workers.items():
        owner = row.get('runtimeOwnerId')
        if not isinstance(owner, str) or not owner:
            raise CleanStartUnchanged('An existing runtime owner must finish before Start fresh.')
        result[identity] = owner
    return result


def _snapshot(manager, *, retiring=False):
    from .recovery import _preference_snapshot
    from .setup import SetupManager
    from .terminal_devices import TerminalDevices
    from . import auth
    _idle(manager, retiring=retiring)
    service = manager.service
    setup = SetupManager(service.data_dir, store=manager.settings)
    access = getattr(service, 'terminal_setup', None)
    devices = access.devices if access else TerminalDevices(service.data_dir, create=False)
    smart = getattr(service, 'smart_tools', None)
    links = getattr(service, 'linked_instances', None)
    return {'preferences': _preference_snapshot(manager), 'shared': setup.clean_start_snapshot(),
            'devices': devices.clean_start_snapshot(), 'access': auth.clean_start_snapshot(service.data_dir),
            'tools': smart.clean_start_snapshot() if smart else None,
            'links': links.clean_start_snapshot() if links else None,
            'appSettings': copy.deepcopy(service.state['settings']), 'runtimeOwners': _runtime_owners(service)}


def _check(manager, args, source):
    review = getattr(manager, 'clean_start_review', None)
    if (not review or args.get('confirmation') != 'RESET'
            or args.get('confirmationToken') != review['token']
            or args.get('operationId') != review['operationId']
            or args.get('sharedHome', False) is not review['sharedHome']
            or _owner(manager.service, source) != review['owner']):
        raise CleanStartUnchanged('Preview Start fresh again in this client and confirm its exact scope.')
    if _snapshot(manager) != review['before']:
        manager.clean_start_review = None
        raise CleanStartUnchanged('The selected settings or installation changed. Preview Start fresh again.')
    return review


def _archive(owner, operation):
    """Keep only the named scope, never copies of revoked credentials."""
    from .recovery import _private_backup_archive
    from .reset_retention import _sync_directory, _sync_file
    path = owner.home / 'backups' / operation / 'private-state.tar.gz'
    content = json.dumps({'version': 1, 'scope': 'cleanStart', 'operationId': operation,
                          'changes': CHANGES, 'retained': RETAINED,
                          'credentialPreimagesRetained': False}).encode()
    with _private_backup_archive(path) as archive:
        entry = tarfile.TarInfo('clean-start.json')
        entry.size, entry.mode = len(content), 0o600
        archive.addfile(entry, io.BytesIO(content))
    _sync_file(path)
    _sync_directory(path.parent)


async def reset(manager, args, command_id, source):
    try:
        return await _reset(manager, args, command_id, source)
    except CleanStartUnchanged:
        raise
    except Exception:
        # YAML/provider/file exceptions may embed their private input. The
        # durable journal, not an exception's text, supplies effect certainty.
        raise ValueError('Start fresh could not verify all selected settings and access. Check its saved outcome; no change was retried.') from None


async def _reset(manager, args, command_id, source):
    from .recovery import _settled_thread
    from .reset_retention import Retention
    from .setup import SetupManager
    from .terminal_devices import TerminalDevices
    from . import auth
    service = manager.service
    if args.get('parts') != ['cleanStart'] or type(args.get('sharedHome', False)) is not bool:
        raise CleanStartUnchanged('Choose Start fresh separately from other reset choices.')
    caller = _owner(service, source)
    if not args.get('apply'):
        async with service.lock:
            manager.clean_start_review = None
            try:
                before = _snapshot(manager)
            except Exception as error:
                message = (str(error) if isinstance(error, CleanStartUnchanged) else
                    'The selected settings or access could not be verified. Nothing was changed.')
                service.state['maintenance'] = {'scope': 'cleanStart', 'resetPreview': {
                    'parts': ['cleanStart'], 'allowed': False, 'sharedHome': args.get('sharedHome', False),
                    'requiresSharedHomeConsent': False, 'message': message,
                    'changes': CHANGES, 'retained': RETAINED, 'externalCredentialsRetained': []},
                    'detail': message}
                service._publish_changes(globals={'maintenance'})
                return
            shared = before['shared']
            cross_app = Path(shared['root']) != service.data_dir
            consent = args.get('sharedHome', False)
            allowed = not cross_app or consent
            review = {'token': uuid.uuid4().hex, 'operationId': uuid.uuid4().hex,
                      'owner': caller, 'before': before, 'sharedHome': consent}
            service.state['maintenance'] = {'scope': 'cleanStart', 'resetPreview': {
                'parts': ['cleanStart'], 'allowed': allowed, 'sharedHome': consent,
                'requiresSharedHomeConsent': cross_app and not consent,
                'message': ('Confirm the named shared-home impact, then preview again.' if not allowed
                            else 'Review the named settings and access before starting fresh.'),
                'sharedScope': {'path': shared['root'], 'affectsOtherApps': cross_app,
                    'detail': 'Saved global connections and keys here are also used by other Amplifier apps and CLI sessions.'},
                'changes': CHANGES, 'retained': RETAINED,
                'externalCredentialsRetained': shared['externalCredentials'],
                **({'confirmationToken': review['token'], 'operationId': review['operationId']} if allowed else {})},
                'detail': 'Start fresh clears only the named settings and access. Chats and installed software stay.'}
            service._publish_changes(globals={'maintenance'})
            if allowed:
                manager.clean_start_review = review
        return
    async with service.lock:
        review = _check(manager, args, source)
    owner = Retention(service.data_dir)
    operation = None
    started = False
    try:
        await _settled_thread(owner.acquire)
        if any(row.get('coverage') == 'cleanStart' and row['state'] != 'successful'
               and row.get('cleanStartEffect') != 'none' for row in owner.state['operations'].values()):
            raise CleanStartUnchanged('An earlier Start fresh has an unverified outcome. Its original record must be reviewed; nothing was repeated.')
        async with service.lock:
            review = _check(manager, args, source)
            operation = owner.begin('in-app', coverage='cleanStart', operation=review['operationId'],
                receipt={'clientId': caller[0], 'tokenHash': hashlib.sha256(review['token'].encode()).hexdigest()})
            _archive(owner, operation)
            manager.clean_start_review = None
            manager.clean_start_active = operation
            before = review['before']
        # Retire only the exact idle owners through the existing acknowledged
        # handshake. A timeout/new input leaves this original operation unknown.
        # This is not conversation Cancel, and it never resends held input.
        def changed():
            try:
                # retire_idle invokes its guard while holding its own runtime
                # admission lock. That lock is the current operation, not new
                # work. All ordinary activity gates run again after it exits.
                current = _snapshot(manager, retiring=True)
                return any(current[key] != before[key] for key in before if key != 'runtimeOwners')
            except Exception:
                return True
        for session_id, runtime_owner in before['runtimeOwners'].items():
            retire = getattr(service.runtime, 'retire_idle', None)
            if not callable(retire) or await retire(session_id, runtime_owner, guard=changed) is not True:
                raise ValueError('The selected idle runtime did not confirm retirement.')
        async with service.lock:
            current = _snapshot(manager)
            if (current['runtimeOwners'] or any(current[key] != before[key]
                    for key in before if key != 'runtimeOwners')):
                raise ValueError('Selected settings or runtime ownership changed during Start fresh.')
            # All credential effects now run synchronously under the state
            # lock; no new app work can enter between this check and effect.
            # Retirement has its own runtime owner. Until this durable marker,
            # no settings/access participant can have run: a new explicit Reset
            # may proceed after those current blockers settle. Never rewrite the
            # failed original, or infer no effect after this marker was saved.
            owner.clean_start_effect(operation, 'started')
            started = True
            SetupManager(service.data_dir, store=manager.settings).clean_start(before['shared'])
            notifications = manager.notifications.clean_start(before['preferences']['notifications'])
            reconcile = getattr(service, 'reconcile_notification_poller', None)
            if callable(reconcile):
                reconcile()
            if before['tools'] is not None:
                service.smart_tools.clean_start(before['tools'])
            if before['links'] is not None:
                service.linked_instances.clean_start(before['links'])
            access = getattr(service, 'terminal_setup', None)
            (access.devices if access else TerminalDevices(service.data_dir, create=False)).clean_start(before['devices'])
            auth.clean_start(service.data_dir, before['access'])
            clear_transient = getattr(service, 'clear_reset_access', None)
            if clear_transient:
                clear_transient()
            service._reset_preference_records(manager, before['preferences'], command_id, operation,
                                               notifications, scope='cleanStart')
            owner.clean_start_effect(operation, 'committed')
            owner.succeed(operation)
    except BaseException as error:
        if operation:
            try:
                owner.load()
                if owner.state['operations'][operation]['state'] == 'successful':
                    manager.clean_start_active = None
                    owner.close()
                    return True  # The final save completed before its caller failed.
                owner.fail(operation)
                if started:
                    await manager.publish(maintenance={'phase': 'unknown', 'scope': 'cleanStart',
                        'operationId': operation, 'detail': 'Start fresh could not verify every change. The original outcome was kept; no change will be repeated automatically.'})
            except BaseException:
                pass
        owner.close()
        manager.clean_start_active = None
        if started and isinstance(error, Exception):
            # A participant may have acted. Keep the journal's original unknown
            # classification authoritative, including errors before its return.
            raise ValueError('Start fresh has an unverified original outcome.') from None
        raise
    try:
        try:
            result = await _settled_thread(owner.cleanup)
            await manager.publish(maintenance={**service.state['maintenance'], 'resetRetention': result})
        except BaseException:
            pass  # The journal and SQLite already contain the terminal outcome.
    finally:
        owner.close()
        manager.clean_start_active = None
    return True


def observation(home, operation, token, client, *, active_operation=None):
    """Read only one proof-bound closed outcome; never restore authentication."""
    from .reset_retention import Retention
    if (not isinstance(operation, str) or not re.fullmatch(r'[a-f0-9]{32}', operation)
            or not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{32}', token)
            or not isinstance(client, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', client)):
        raise ValueError('Reset outcome is unavailable.')
    owner = Retention(home)
    if not owner.root.exists():
        raise ValueError('Reset outcome is unavailable.')
    row = owner.load()['operations'].get(operation, {})
    receipt = row.get('receipt', {})
    if (row.get('coverage') != 'cleanStart' or receipt.get('clientId') != client
            or not hmac.compare_digest(receipt.get('tokenHash', ''), hashlib.sha256(token.encode()).hexdigest())):
        raise ValueError('Reset outcome is unavailable.')
    if row['state'] == 'successful':
        phase = 'ready'
    elif row['state'] == 'pending' and active_operation == operation:
        phase = 'accepted'
    else:
        # This says only that no settings/access participant began. Runtime
        # retirement and current admission remain with their existing owners.
        phase = 'unchanged' if row['cleanStartEffect'] == 'none' else 'unknown'
    return {'operationId': operation, 'scope': 'cleanStart', 'phase': phase}
