"""Sandbox provider for the existing task resource and operation owners.

Only the isolated worker imports Sandbox. Configuration selects an already
installed tool and prepared baseline; reading or using it never installs either.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

from filelock import FileLock, Timeout as LockTimeout

REPOSITORY = 'https://github.com/bkrabach/amplifier-smart-tool-sandbox'
FIELDS = {'stateRoot', 'baselineId', 'baselineRevision', 'name', 'location', 'retention', 'network', 'profile'}


def settings(value):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError('Choose the complete prepared Sandbox location and baseline.')
    for key in ('baselineId', 'name', 'location'):
        if (not isinstance(value[key], str) or not 1 <= len(value[key]) <= 120
                or any(ord(c) < 32 for c in value[key])):
            raise ValueError('The Sandbox needs a clear environment and computer name.')
    if type(value['baselineRevision']) is not int or value['baselineRevision'] < 1:
        raise ValueError('Choose an exact prepared Sandbox baseline revision.')
    if (value['retention'] not in {'destroy', 'retain-on-failure', 'persistent'}
            or value['network'] not in {'none', 'internet-only'}
            or value['profile'] not in {'installer', 'automation'}):
        raise ValueError('Choose a supported Sandbox retention, network and workload policy.')
    root = value['stateRoot']
    if not isinstance(root, str) or '\x00' in root or not Path(root).is_absolute() or '..' in Path(root).parts:
        raise ValueError('Sandbox requires its existing private absolute state directory.')
    return dict(value)


def validate_configuration(app, value):
    if os.name != 'posix':
        raise ValueError('This Sandbox adapter requires its POSIX helper; native Windows integration is not qualified.')
    if set(value) != {'enabled', 'backend', 'installationId', 'commit', 'sandbox'}:
        raise ValueError('Sandbox settings must remain separate from Docker and Incus settings.')
    selected = settings(value['sandbox'])
    identity, commit = value['installationId'], value['commit']
    if (not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{24}', identity)
            or not isinstance(commit, str) or not re.fullmatch('[a-f0-9]{40}', commit)):
        raise ValueError('Select an exact installed Sandbox source.')
    rows = getattr(getattr(app, 'smart_tools', None), 'state', {}).get('installations', ())
    installed = next((item for item in rows if item.get('id') == identity), None)
    if (not installed or installed.get('status') != 'installed' or installed.get('commit') != commit
            or installed.get('repository', '').removesuffix('.git') != REPOSITORY):
        raise ValueError('Install the selected Sandbox package before enabling its provider.')
    root = app.data_dir / 'smart-tools' / 'installs' / identity
    python = root / 'venv' / 'bin' / 'python'
    if installed.get('python') != str(python) or not python.is_file() or root.is_symlink() or (root / 'venv').is_symlink():
        raise ValueError('The exact installed Sandbox interpreter is unavailable.')
    state = Path(selected['stateRoot'])
    if any(p.is_symlink() for p in (state, *state.parents)):
        raise ValueError('The prepared Sandbox state directory was replaced.')
    info = state.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Sandbox requires an existing private state directory owned by this account.')
    return {**value, 'sandbox': selected, 'python': str(python)}, 'configured', (
        f"Sandbox · {selected['name']} · on {selected['location']}. "
        'The installed provider is configured; guest and desktop readiness have not been checked.')


def public(home, row):
    from .task_resources import directory
    return {key: value for key, value in {
        'id': row['id'], 'sessionId': row['sessionId'], 'workspaceId': row['workspaceId'],
        'revision': row['revision'], 'profileId': 'sandbox', 'provider': 'sandbox',
        'name': row['sandboxName'], 'location': row['sandboxLocation'],
        'status': row.get('environmentState', 'unknown'), 'sandbox': row.get('sandboxBinding'),
        'readiness': row.get('sandboxReadiness'), 'sourceCopied': False,
        'lastOperation': row.get('lastOperation'), 'lastInspection': row.get('lastInspection'),
        'observation': row.get('observation'), 'reason': row.get('reason'),
        'retention': {'path': str(directory(home, row)), 'policy': row['sandboxRetention'],
                      'receiptsPreserved': True, 'guestFilesExported': False},
    }.items() if value is not None}


def project(home, row, request):
    from . import task_environments as owner
    result = request['result']
    changes = {'pendingRequest': None}
    if request['action'] == 'workspace.environments.reconcile':
        # Inspection never terminalizes a different unknown command.
        changes['lastInspection'] = request
    else:
        changes['lastOperation'] = request
    if result.get('sandbox'):
        changes['sandboxBinding'] = result['sandbox']
    if result.get('readiness'):
        changes['sandboxReadiness'] = result['readiness']
    if request['state'] == 'outcome_unknown' and request['action'] == 'workspace.environments.execute':
        changes['uncertainCommand'] = request['requestId']
    if request['action'] == 'workspace.environments.start' and result.get('effectAdmitted') is False:
        changes.update(environmentState='not-started', backendAdmitted=False)
    if result.get('ok') or result.get('commandCompleted'):
        changes.update(environmentState=result['status'], reason=None)
        if request['action'] in {'workspace.environments.stop', 'workspace.environments.remove'}:
            changes['uncertainCommand'] = None
        if result['status'] == 'removed':
            changes['status'] = 'retired'
    elif result.get('effectAdmitted') is not False:
        changes.update(environmentState='unknown', reason=result.get('message'))
    return owner.save(home, row, **changes)


def effect(app, row, action, args, config, request, admit):
    from . import task_environments as owner
    from . import task_resources as storage
    home, sid = app.data_dir, row['sessionId']
    dispatched = locked = False
    lock = FileLock(str(home / 'workspace-resources' / ('environment-' + row['id'] + '.lock')), timeout=0)
    try:
        lock.acquire()
        locked = True
        admit()
        row = owner.get(home, sid, row['id'])
        if action != 'start' and row['revision'] != args['expectedRevision']:
            raise ValueError('The environment changed. Inspect its current revision.')
        if row.get('backendType') != 'sandbox' or row['backendKey'] != owner.config_key(config):
            raise ValueError('The original Sandbox provider changed.')
        if row.get('pendingRequest'):
            prior = app.operations.requests.read(sid, row['pendingRequest'])
            if owner.confirmed_result(row, prior):
                row = project(home, row, prior)
            elif action != 'reconcile':
                raise ValueError('The earlier Sandbox operation is unsettled. Inspect its original result.')
            else:
                # The same per-resource lock is now held; the old host executor
                # ended without a receipt. Observation never repeats its effect.
                if prior.get('state') == 'admitting':
                    prior = app.operations.requests.finish(prior, 'outcome_unknown',
                        message='The operation ended without a confirmed result; nothing was replayed.')
                row = owner.save(home, row, pendingRequest=None, lastOperation=prior,
                    **({'uncertainCommand': prior['requestId']}
                       if prior.get('action') == 'workspace.environments.execute' else {}))
        if row.get('uncertainCommand') and action == 'execute':
            raise ValueError('The earlier Sandbox command is unknown. Inspection cannot prove it ended; normal stop remains available.')
        if action == 'start':
            row = storage.allocate(home, row, admit)
        elif storage.observe(home, row)['observation'] != 'present':
            raise ValueError('The retained Sandbox owner directory changed.')
        if row['status'] == 'retired' and action != 'reconcile':
            raise ValueError('This Sandbox has already been released.')
        admit()
        if (action == 'remove' and not row.get('backendAdmitted')
                and row.get('lastOperation', {}).get('state') == 'failed'
                and row['lastOperation'].get('result', {}).get('effectAdmitted') is False):
            result = {'ok': True, 'status': 'removed',
                      'message': 'No guest was admitted. Its local operation receipts are retained.'}
        else:
            row = owner.save(home, row, pendingRequest=request['requestId'], backendAdmitted=True)
            dispatched = True
            result = owner.invoke(config, home, row, action, args)
        state = ('completed' if result.get('ok') else 'failed' if result.get('effectAdmitted') is False
                 or result.get('commandCompleted') else 'outcome_unknown')
        request = app.operations.requests.finish(request, state, resourceId=row['id'], result=result,
            message=result.get('message', 'The result is retained; this request will not replay.'))
        row = project(home, row, request)
    except BaseException as exc:
        recorded = app.operations.requests.read(sid, request['requestId'])
        if owner.confirmed_result(row, recorded):
            request = recorded
            if locked:
                row = project(home, row, recorded)
        else:
            result = {'ok': False, 'status': 'unknown' if dispatched else 'not-started',
                      'message': 'Sandbox did not return a confirmed result. Inspect the original environment; nothing was replayed.' if dispatched else str(exc)[:500]}
            if not dispatched:
                result.update(effectAdmitted=False, code='environment_lock_contended' if isinstance(exc, LockTimeout) else 'sandbox_not_admitted')
            request = app.operations.requests.finish(request, 'outcome_unknown' if dispatched else 'failed',
                resourceId=row['id'], result=result, message=result['message'])
            if locked:
                row = project(home, row, request)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
    finally:
        if locked:
            lock.release()
    return {'resource': public(home, row), 'request': request}


def observe(app, row, config):
    """Ordinary list observes only a known identity, never scans or acquires."""
    from . import task_environments as owner
    if not row.get('sandboxBinding') or row.get('pendingRequest') or row['status'] == 'retired':
        return public(app.data_dir, row)
    try:
        with FileLock(str(app.data_dir / 'workspace-resources' / ('environment-' + row['id'] + '.lock')), timeout=0):
            row = owner.get(app.data_dir, row['sessionId'], row['id'])
            selected = owner.resolve_configuration(app, row, config)
            observed = owner.invoke(selected, app.data_dir, row, 'read', {})
            # Passive reads do not accept a different generation or repair receipts.
            return public(app.data_dir, {**row,
                'observation': {'status': 'observed' if observed.get('ok') else 'unverified',
                                'environmentState': observed.get('status', 'unknown')},
                **({'sandboxReadiness': observed['readiness']} if observed.get('ok') else {})})
    except (OSError, ValueError, TimeoutError, LockTimeout):
        return public(app.data_dir, {**row, 'observation': {'status': 'unverified'}})
