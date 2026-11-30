"""Conversation selection and presentation over the public Amplifier Reach caller.

No browser driver, device credentials, input lock or model runtime lives here.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid
from urllib.parse import urlsplit

from .errors import AppError

CALL = 'amplifier_reach_call'
INTERRUPT = 'amplifier_reach_interrupt'
TOOLS = frozenset({CALL, INTERRUPT, 'amplifier_reach_methods',
                   'amplifier_reach_perform', 'amplifier_reach_decide'})


def definitions(schema, string):
    selection = {'sessionId': string(200), 'deviceId': string(200)}
    target = {'type': 'object'}
    return {
        'computers.list': ('List connected computers and setup availability without capturing content.', schema({'sessionId': string(200)}, [])),
        'computers.status': ('Read the selected computer and current task activity; no capture.', schema({'sessionId': string(200)}, [])),
        'computers.select': ('Choose a computer and optional complete public target identity for this chat.', schema({**selection, 'target': target}, ['sessionId', 'deviceId'])),
        'computers.targets': ('Discover public browser and desktop target identities on the selected computer.', schema(selection, [])),
        'computers.connect': ('Reuse the installed Amplifier Reach caller and connect an authorized computer. Return contextual setup if missing.', schema(selection, [])),
        'computers.manage': ('Open Amplifier Reach setup for this computer with a short-lived handoff.', schema({**selection, 'section': {'enum': ['workspace', 'profiles', 'access', 'connections', 'settings']}}, [])),
        'computers.preview': ('Explicitly observe the selected target; returns typed image content and geometry.', schema({**selection, 'target': target}, [])),
        'computers.interrupt': ('Interrupt this chat’s current computer attempt. New work needs no Resume.', schema(selection, ['sessionId'])),
        'computers.call': ('Call a discovered public Amplifier Reach tool. Read its current schema and methods first; preserve work/request identities.', schema({**selection, 'name': {'enum': sorted(TOOLS)}, 'arguments': {'type': 'object'}}, ['sessionId', 'name', 'arguments'])),
    }


def payload(result):
    """Read MCP structured output without flattening its separately typed images."""
    if result.get('isError'):
        detail = result.get('structuredContent') or {}
        raise AppError(detail.get('message') or 'Amplifier Reach could not complete this request. Inspect its result before retrying.', 409, code=detail.get('code', 'computer_unavailable'), receipt=result)
    value = result.get('structuredContent')
    if value is None:
        value = next((json.loads(row['text']) for row in result.get('content', [])
                      if row.get('type') == 'text' and row.get('text', '').startswith(('{', '['))), {})
    return value


class Computers:
    def __init__(self, service):
        self.service = service
        self.activity = {}
        self.readiness = {}
        self.running = {}
        self.epochs = {}
        self.perform_locks = {}
        self.selection_epochs = {}
        self.readiness_checked = {}

    @property
    def selections(self):
        return self.service.state.get('computerSelections', {})

    @property
    def manager(self):
        if self.service.smart_tools is None:
            raise AppError('Computer connections are not available yet.', 409)
        return self.service.smart_tools

    def rows(self):
        if self.service.smart_tools is None:
            return []
        return [row for row in self.manager.state['servers']
                if row.get('integration') == 'amplifier-reach'
                or {CALL, INTERRUPT}.issubset({tool.get('name') for tool in row.get('tools', [])})]

    def recognized(self, identity, name):
        return name in TOOLS and identity in {row["id"] for row in self.rows()}

    def project(self, sid=None):
        devices = []
        for row in self.rows():
            ready = self.readiness.get(row['id'], {})
            devices.append({'id': row['id'], 'name': row['name'],
                'state': ('offline' if row.get('connectionState') != 'ready' else 'ready' if ready.get('ready') is True else 'needs_setup'),
                'accessMode': ready.get('device', {}).get('access_mode') or ready.get('capabilities', {}).get('access_mode'),
                'setupRequired': bool(ready.get('issues')),
                'canManage': row.get('connectionState') == 'ready',
                'device': ready.get('device'), 'issues': ready.get('issues', [])})
        return {'sessionId': sid, 'devices': devices, 'selected': copy.deepcopy(self.selections.get(sid)),
                'activity': copy.deepcopy(self.activity.get(sid, {'state': 'idle', 'canInterrupt': False})),
                'setup': {'available': True, 'kind': 'reach-setup'}}

    @staticmethod
    def executable():
        # Deployment/setup owns this path, never a model-supplied executable.
        configured = os.environ.get('AMPLIFIER_REACH_EXECUTABLE')
        if configured:
            path = Path(configured).expanduser()
            return str(path) if path.is_file() else None
        from .reach_delivery import prepared_caller
        prepared = prepared_caller()
        if prepared:
            return prepared
        bundled = Path(__file__).parent / 'reach_caller' / ('amplifier-reach.exe' if os.name == 'nt' else 'amplifier-reach')
        return str(bundled) if bundled.is_file() else shutil.which('amplifier-reach')

    async def cli(self, *args):
        executable = self.executable()
        if not executable:
            return {'status': 'not_installed', 'ready': False,
                    'error': {'message': 'Install Amplifier Reach on this computer to connect it.'}}
        process = await asyncio.create_subprocess_exec(executable, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL, limit=1_048_577)
        try:
            # The public setup operation owns its startup deadline and any
            # unconfirmed-outcome receipt. Caller cancellation still terminates
            # this subprocess below; do not race setup with a second timer.
            chunks, size = [], 0
            while chunk := await process.stdout.read(min(65_536, 1_048_577 - size)):
                size += len(chunk)
                if size > 1_048_576:
                    raise AppError('Computer setup returned too much data.', 409)
                chunks.append(chunk)
            await process.wait()
            value = json.loads(b''.join(chunks))
            if not isinstance(value, (dict, list)):
                raise ValueError('Invalid setup response')
            # Reach can exit nonzero with a useful structured not-ready result.
            return value
        except ValueError as exc:
            raise AppError('Amplifier Reach setup did not finish. Check its installation before trying again.', 409) from exc
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    def selected(self, sid, args):
        selection = self.selections.get(sid, {})
        identity = args.get('deviceId') or selection.get('deviceId')
        if not identity:
            raise AppError('Choose or connect a computer first.', 409, code='computer_not_selected')
        if identity not in {row['id'] for row in self.rows()}:
            raise AppError('The selected computer is no longer connected. Choose it again.', 409)
        return identity

    async def tool(self, identity, name, arguments, *, independent=False, guard=None):
        if self.manager._server(identity).get('connectionState') != 'ready':
            await self.manager.connect(identity)
        return await self.manager.call_tool(identity, name, arguments, origin='agent',
            timeout_seconds=None if name in TOOLS and not independent else 30,
            independent=independent, dispatch_guard=guard)

    async def call(self, identity, method, params=None, **options):
        return await self.tool(identity, CALL, {'method': method, 'params': params or {}}, **options)

    async def ensure_caller(self):
        executable = self.executable()
        if not executable and os.environ.get('AMPLIFIER_REACH_EXECUTABLE'):
            raise AppError('The configured Amplifier Reach executable is missing. Repair that configured path before connecting.', 409)
        if executable:
            probe = await asyncio.create_subprocess_exec(executable, 'installation', '--help',
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(probe.wait(), 10)
                if probe.returncode == 0:
                    return executable
            finally:
                if probe.returncode is None:
                    probe.kill()
                    await probe.wait()
            if os.environ.get('AMPLIFIER_REACH_EXECUTABLE'):
                raise AppError('The configured Amplifier Reach caller does not support installation readiness. Update that configured caller.', 409)
        from .reach_delivery import ensure_caller
        return await ensure_caller()

    async def connect(self, args, origin="ui"):
        identity = args.get('deviceId')
        local_device = None
        if not identity:
            executable = await self.ensure_caller()
            setup = await self.cli('installation', 'ensure')
            if not setup.get('ready'):
                return {'kind': 'native-install' if setup.get('status') == 'not_installed' else 'reach-setup', **setup}
            local_device = setup.get('device', {}).get('device_id')
            if not local_device:
                raise AppError('Amplifier Reach did not confirm this computer’s identity. Check its installation before connecting.', 409)
            inventory = await self.cli('connections')
            entries = inventory if isinstance(inventory, list) else inventory.get('connections', [])
            for item in entries:
                alias = item['id']
                key = 'reach-' + hashlib.sha256(alias.encode()).hexdigest()[:20]
                previous = next((row for row in self.rows() if row['id'] == key), None)
                if previous is None or previous.get('reachDevice') == alias and previous.get('command') != executable:
                    if any(record['deviceId'] == key for running in self.running.values() for record in running.values()):
                        raise AppError('This computer is in use. Finish or interrupt its current task before updating its caller.', 409)
                    await self.manager.configure({'id': key, 'name': item.get('name') or alias,
                        'command': executable, 'args': ['--device', alias, 'mcp'],
                        'integration': 'amplifier-reach', 'reachDevice': alias,
                        'reachLocal': item.get('device_id') == setup.get('device', {}).get('device_id')})
                if item.get('device_id') == local_device:
                    identity = key
            if identity is None:
                # A saved remote "default" may hide the local helper in Reach's
                # saved inventory. Bind the authenticated setup identity through
                # its public --local selector, without rewriting any saved alias.
                identity = 'reach-local-' + hashlib.sha256(local_device.encode()).hexdigest()[:20]
                previous = next((row for row in self.rows() if row['id'] == identity), None)
                if previous is not None and not (previous.get('reachLocal') is True
                        and previous.get('reachDevice') == '' and previous.get('args') == ['--local', 'mcp']):
                    raise AppError('This local computer connection name is already configured differently. Keep that connection and repair its setup before continuing.', 409)
                if previous is None or previous.get('command') != executable:
                    if any(record['deviceId'] == identity for running in self.running.values() for record in running.values()):
                        raise AppError('This computer is in use. Finish or interrupt its current task before updating its caller.', 409)
                    await self.manager.configure({'id': identity, 'name': 'This computer',
                        'command': executable, 'args': ['--local', 'mcp'],
                        'integration': 'amplifier-reach', 'reachDevice': '', 'reachLocal': True})
        await self.manager.connect(identity)
        result = await self.probe_readiness(identity)
        if local_device and result.get('device', {}).get('device_id') != local_device:
            raise AppError('The connected helper does not match this computer’s setup identity. Inspect the saved connection before sending input.', 409)
        if (origin in {'ui', 'user'} and result.get('device', {}).get('access_mode') == 'full-computer'
                and result.get('capabilities', {}).get('native', {}).get('platform') == 'macos'
                and any(issue.get('missing') for issue in result.get('issues', []) if isinstance(issue, dict))):
            result = {**result, 'setup': payload(await self.call(identity, 'native.request_permissions', {'kind': 'all'}))}
            self.readiness[identity] = result
        return {'kind': 'reach-setup', 'deviceId': identity, **result}

    async def interrupt(self, sid):
        self.epochs[sid] = self.epochs.get(sid, 0) + 1
        active = list(self.running.get(sid, {}).values())
        receipts = []
        seen = set()
        for record in active:
            key = (record['deviceId'], record['taskId'])
            if key in seen:
                continue
            seen.add(key)
            try:
                # Scope the attempt, never another conversation using this device.
                receipt = await self.tool(record['deviceId'], INTERRUPT,
                    {'scope': 'task:' + record['taskId']}, independent=True)
                receipts.append(receipt)
            except Exception as exc:
                receipts.append({'isError': True, 'message': str(exc),
                    'effect': 'unknown', 'taskId': record['taskId']})
        self.activity[sid] = {'state': 'interrupted', 'summary': 'Interrupted', 'canInterrupt': False}
        return {'state': 'interrupted', 'results': receipts, 'effects': 'not_rolled_back'}

    async def probe_readiness(self, identity):
        native = self.readiness.get(identity, {}).get('device', {}).get('access_mode') == 'full-computer'
        result = payload(await self.call(identity, 'caller.readiness', {'require_native': native}))
        if not native and result.get('device', {}).get('access_mode') == 'full-computer':
            result = payload(await self.call(identity, 'caller.readiness', {'require_native': True}))
        self.readiness[identity] = result
        return result

    async def refresh_setup(self):
        # Setup completion is observed; this read never starts or enrolls a device.
        for row in self.rows():
            identity = row['id']
            if (row.get('connectionState') != 'ready' or self.readiness.get(identity, {}).get('ready') is True
                    or time.monotonic() - self.readiness_checked.get(identity, -10) < 3):
                continue
            self.readiness_checked[identity] = time.monotonic()
            try:
                await asyncio.wait_for(self.probe_readiness(identity), 5)
            except Exception:
                # Retain the last observed setup issue; a timeout is not readiness.
                pass

    async def dispatch(self, action, args, origin, caller=None, command_id=None):
        if action != 'computers.call':
            return await self._dispatch(action, args, origin, caller, command_id)
        sid = args.get('sessionId') or caller
        if origin == 'agent' and (not caller or sid != caller):
            raise AppError('Computer operations belong to the calling conversation.', 403)
        identity = self.selected(sid, args)
        call_args = {'id': identity, 'sessionId': sid, 'name': args['name'], 'arguments': args['arguments']}
        previous = self.manager.operation(command_id) if command_id else None
        if previous is not None:
            expected = {key: call_args[key] for key in ('id', 'sessionId', 'name')}
            if previous.get('target') != expected or previous.get('arguments') != self.manager._redact(args['arguments']):
                raise AppError('This command identity belongs to a different computer request. Inspect its receipt before issuing new work.', 409)
            return {'accepted': True, 'effects': [], 'result': previous, 'duplicate': True}
        result = await self.manager.command('smartTools.call', call_args,
            command_id or uuid.uuid4().hex, origin)
        return {'accepted': True, 'effects': [], 'result': result}

    async def _dispatch(self, action, args, origin, caller=None, command_id=None):
        sid = args.get('sessionId') or caller or self.service.state.get('selectedSessionId')
        if origin == 'agent' and (not caller or sid != caller):
            raise AppError('Computer operations must belong to the calling conversation.', 409)
        if sid:
            self.service._session(sid)
        operation = action.removeprefix('computers.')
        if operation in {'list', 'status'}:
            await self.refresh_setup()
            result = self.project(sid)
        elif operation == 'connect':
            result = await self.connect(args, origin)
        elif operation == 'interrupt':
            result = await self.interrupt(sid)
        else:
            identity = self.selected(sid, args)
            if operation == 'select':
                if not sid:
                    raise AppError('Choose a conversation first.', 409)
                async with self.service.lock:
                    self.selection_epochs[sid] = self.selection_epochs.get(sid, 0) + 1
                    self.service.state.setdefault('computerSelections', {})[sid] = {'deviceId': identity, **({'target': copy.deepcopy(args['target'])} if args.get('target') else {})}
                    self.service._publish_changes(globals={'computerSelections'})
                result = self.project(sid)
            elif operation == 'targets':
                result = {'deviceId': identity, 'targets': []}
                ready = self.readiness.get(identity) or await self.probe_readiness(identity)
                self.readiness[identity] = ready
                routes = ['browser']
                if (ready.get('device', {}).get('access_mode') or ready.get('capabilities', {}).get('access_mode')) != 'browser-only':
                    routes.append('desktop')
                for route in routes:
                    inventory = payload(await self.call(identity, route + '.targets'))
                    entries = inventory if isinstance(inventory, list) else inventory.get('targets', [])
                    result['targets'].extend({'target': row, 'kind': row.get('kind', route),
                        'label': row.get('title') or row.get('name') or row.get('url') or row.get('id'),
                        **({'profile': row['profile']} if row.get('profile') else {})} for row in entries)
            elif operation == 'manage':
                if origin == 'agent':
                    return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage', 'state': 'needs_setup', 'reason': 'Open Computers → Manage in the app to configure this computer.'}}
                if self.manager._server(identity).get('reachLocal'):
                    # CLI open owns the local dashboard; authenticate both identities
                    # before using it. Never reinterpret a remote helper's loopback.
                    selected = await self.probe_readiness(identity)
                    local = await self.cli('installation', 'inspect')
                    if (local.get('ready') and local.get('device', {}).get('device_id')
                            == selected.get('device', {}).get('device_id')):
                        opened = await self.cli('open')
                        return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage',
                            'opened': opened.get('status') == 'opened', 'state': opened.get('status', 'needs_setup'),
                            **({'reason': opened['error'].get('message')} if isinstance(opened.get('error'), dict) else {})}}
                result = payload(await self.call(identity, 'caller.handoff', {'section': args.get('section', 'workspace')}))
                if result.get('local_only'):
                    return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage', 'state': 'needs_setup', 'reason': 'Open Amplifier Reach on the selected computer. Its local setup address cannot be opened from a different device.'}}
                url = urlsplit(result.get('url', ''))
                if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password:
                    raise AppError('Amplifier Reach returned an invalid setup address.', 409)
                result = {'kind': 'reach-manage', **result}
            else:
                selection = self.selections.get(sid, {})
                target = args.get('target') or selection.get('target')
                name, arguments = args.get('name', CALL), copy.deepcopy(args.get('arguments', {}))
                if operation == 'preview':
                    if not target:
                        raise AppError('Choose a window to preview.', 409)
                    arguments = {'method': ('browser' if target.get('kind') == 'browser' else 'desktop') + '.observe',
                                 'params': {'target': target, 'screenshot': True}}
                if operation not in {'preview', 'call'}:
                    raise AppError('Unknown computer operation.')
                if name == CALL and arguments.get('method') == 'caller.handoff':
                    raise AppError('Use Computers → Manage for private setup. Handoff credentials do not belong in agent transcripts.', 403)
                task_id = 'unified-' + hashlib.sha256((str(sid) + ':' + str(self.epochs.get(sid, 0))).encode()).hexdigest()[:32]
                # The caller executes one attempt using this task fence. A later
                # call is new work; neither transport nor host replays effects.
                if name in {'amplifier_reach_perform', 'amplifier_reach_decide'}:
                    arguments['task_id'] = task_id
                elif name == CALL:
                    # Caller wrappers have their own strict public signatures.
                    # Only helper operations accept the task fence.
                    if not arguments.get('method', '').startswith('caller.'):
                        arguments.setdefault('params', {})['task'] = task_id
                    arguments.setdefault('request_id', 'unified-' + (command_id or uuid.uuid4().hex))
                epoch = self.epochs.get(sid, 0)
                selection_epoch = self.selection_epochs.get(sid, 0)
                def current():
                    if self.epochs.get(sid, 0) != epoch:
                        raise AppError('This attempt was interrupted before dispatch. Observe again for new work.', 409)
                    if self.selection_epochs.get(sid, 0) != selection_epoch:
                        raise AppError('The selected computer or window changed before dispatch. Observe the new selection before continuing.', 409)
                task = asyncio.current_task()
                record = {'taskId': task_id, 'deviceId': identity, 'epoch': epoch,
                          'target': arguments.get('target') or arguments.get('params', {}).get('target') or (target if operation == 'preview' else {})}
                if record['target']:
                    self.service.state.setdefault('computerSelections', {})[sid] = {'deviceId': identity, 'target': copy.deepcopy(record['target'])}
                self.running.setdefault(sid, {})[task] = record
                self.activity[sid] = {'state': 'working', 'summary': 'Using the selected computer', 'canInterrupt': True, 'deviceId': identity, 'target': record['target']}
                self.service._publish_changes(globals={'computerSelections'})
                perform_lock = self.perform_locks.setdefault(sid, asyncio.Lock()) if name == 'amplifier_reach_perform' else None
                acquired = False
                outcome = 'unavailable'
                try:
                    if perform_lock is not None:
                        await perform_lock.acquire()
                        acquired = True
                    current()
                    result = await self.tool(identity, name, arguments, guard=current)
                    observed_result = payload(result) if not result.get('isError') else {}
                    if isinstance(observed_result, dict) and 'request_id' in observed_result and isinstance(observed_result.get('result'), dict):
                        observed_result = observed_result['result']
                    returned_target = observed_result.get('target') if isinstance(observed_result, dict) else None
                    if (self.epochs.get(sid, 0) == epoch
                            and self.selection_epochs.get(sid, 0) == selection_epoch
                            and isinstance(returned_target, dict) and returned_target.get('id')):
                        self.service.state.setdefault('computerSelections', {})[sid] = {'deviceId': identity, 'target': returned_target}
                    # Preserve completed or partial receipts even when Interrupt
                    # raced with the response; dispatch guards fence queued work.
                    if operation == 'preview':
                        observed = payload(result)
                        image = next((item for item in result.get('content', []) if item.get('type') == 'image'), None)
                        result = {'sessionId': sid, 'deviceId': identity, 'target': target,
                                  'image': image, 'capturedAt': time.time(),
                                  'observation': observed}
                    outcome = 'finished' if not result.get('isError') else 'unavailable'
                except asyncio.CancelledError:
                    await asyncio.shield(self.interrupt(sid))
                    raise
                finally:
                    if acquired:
                        perform_lock.release()
                    self.running.get(sid, {}).pop(task, None)
                    pending = [row for row in self.running.get(sid, {}).values()
                               if row['epoch'] == self.epochs.get(sid, 0)]
                    if pending:
                        remaining = pending[-1]
                        self.activity[sid] = {'state': 'working', 'summary': 'Using the selected computer',
                            'canInterrupt': True, 'deviceId': remaining['deviceId'], 'target': remaining['target']}
                    elif self.epochs.get(sid, 0) == epoch:
                        self.activity[sid] = {'state': outcome, 'summary': 'Computer operation returned', 'canInterrupt': False}
                    self.service._publish_changes(globals={'computerSelections'})
        self.service._publish_changes(globals={'computerSelections'})
        return {'accepted': True, 'revision': self.service.state['revision'], 'effects': [], 'result': result}
