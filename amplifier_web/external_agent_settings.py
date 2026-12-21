"""External ACP launch settings in the existing private server configuration."""
from __future__ import annotations

import copy
import hashlib
import json
import uuid

from .acp_participant import endpoint
from .deployment import load_server_config, save_server_config
from .errors import AppError


_AGENT_FIELDS = (
    'id', 'label', 'command', 'args', 'cwd', 'sessionCwd', 'includeChatWorkspace',
    'externalCanvas', 'externalOutputs', 'externalQuestions', 'externalReturns', 'instanceId',
)
# Retired keys from older server.yaml files are ignored on load and omitted on save.
_LEGACY_IGNORED_FIELDS = frozenset({'externalOutbox', 'outbox'})


def definitions(schema, string):
    identity = {**string(100), 'minLength': 1}
    agent = schema({
        'id': identity, 'label': {**string(200), 'minLength': 1},
        'command': {**string(4000), 'minLength': 1},
        'args': {'type': 'array', 'maxItems': 256, 'items': string(4000)},
        'cwd': string(4000), 'sessionCwd': string(4000), 'includeChatWorkspace': {'type': 'boolean'},
        'externalCanvas': {'type': 'boolean'},
        'externalOutputs': {'type': 'boolean'}, 'externalQuestions': {'type': 'boolean'},
        'externalReturns': {'type': 'boolean'},
        'instanceId': string(100),
    }, ['label', 'command'])
    return {
        'externalAgents.discoverInstance': (
            'Owner-only: verify an Instance descriptor and propose a native ACP bridge entry. No remote commands are trusted. Optional save requires a verified HTTPS bridge prerequisite.',
            schema({'url': string(4000), 'id': string(100), 'tokenFile': string(4000), 'observeTokenFile': string(4000),
                    'caFile': string(4000), 'expectedInstanceId': string(100),
                    'save': {'type': 'boolean'}}, ['url'])),
        'conversation.participantConfigure': ('Set an advertised option on one saved ACP agent session.', schema({
            'sessionId': string(200), 'participantId': identity, 'expectedRevision': string(64),
            'configId': string(200), 'value': string(500)},
            ['sessionId','participantId','expectedRevision','configId','value'])),
        'externalAgents.list': ('List saved external agent names for chat creation; no launch arguments or credentials.', schema({}, [])),
        'externalAgents.get': ('Read one private external launch configuration. Agents use existing global connections authority.', schema({'id': identity}, ['id'])),
        'externalAgents.save': ('Save an external launch configuration for immediate use. Omit id to add; existing entries require their expectedRevision. Does not connect, install or rebind existing chats.', schema({'agent': agent, 'expectedRevision': string(64)}, ['agent'])),
        'externalAgents.remove': ('Remove an external launch configuration at its expectedRevision. Keeps chats, history and already accepted work.', schema({'id': identity, 'expectedRevision': string(64)}, ['id', 'expectedRevision'])),
    }


def _rows(config):
    rows = config.get('externalAgents', [])
    if not isinstance(rows, list):
        raise AppError('externalAgents in the server configuration must be a list.')
    return rows


def _config(service):
    config = getattr(service, 'server_config', None)
    return config if config is not None else load_server_config(service.data_dir)


def revision(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def catalog(service):
    return {'agents': [{'id': row['id'], 'label': row['label'], 'revision': revision(row)}
                       for row in _rows(_config(service))
                       if isinstance(row, dict) and isinstance(row.get('id'), str)
                       and isinstance(row.get('label'), str)]}


def read(service, identity):
    row = next((row for row in _rows(_config(service))
                if isinstance(row, dict) and row.get('id') == identity), None)
    if row is None:
        raise AppError('This external agent is not configured on this host.', 404)
    return {'revision': revision(row), 'agent': copy.deepcopy({key: row[key] for key in _AGENT_FIELDS if key in row})}


def mutate(service, action, args, command_id=None):
    """Called under the host action lock; save before changing the live selection."""
    selected = None
    generated = False
    if action == 'externalAgents.save':
        selected = copy.deepcopy(args['agent'])
        generated = 'id' not in selected
        selected.setdefault('id', str(uuid.uuid5(uuid.NAMESPACE_URL,
            'amplifier-external-agent:' + command_id) if command_id else uuid.uuid4()))
        try:
            selected = endpoint({'externalAgents': [selected]}, selected['id'])
        except ValueError as exc:
            raise AppError(str(exc)) from None
        identity = selected['id']
    else:
        identity = args['id']
    # Read the canonical file now, retaining unrelated settings changed since
    # this host started. Its existing atomic/private writer owns publication.
    config = load_server_config(service.data_dir)
    rows = list(_rows(config))
    index = next((index for index, row in enumerate(rows)
                  if isinstance(row, dict) and row.get('id') == identity), None)
    # The private file can commit before the ordinary command receipt. Recover
    # that exact creation without publishing a second row or replaying a write.
    recovered = bool(generated and command_id and index is not None
                     and args.get('expectedRevision') is None and rows[index] == selected)
    if index is not None and not recovered and args.get('expectedRevision') != revision(rows[index]):
        raise AppError('This external agent changed. Reload its settings before saving or removing it.', 409)
    if index is None and args.get('expectedRevision') is not None:
        raise AppError('This external agent was removed. Reload its settings before saving it.', 409)
    previous = rows[index] if index is not None else None
    if action == 'externalAgents.remove':
        if index is None:
            raise AppError('This external agent is not configured on this host.', 404)
        rows.pop(index)
    elif recovered:
        pass
    elif index is None:
        rows.append(selected)
    else:
        # Clients that do not yet expose an externalCanvas toggle omit the key on edit.
        # Preserve an explicit False unless the caller explicitly passed externalCanvas.
        if 'externalCanvas' not in args['agent'] and previous.get('externalCanvas') is False:
            try:
                selected = endpoint({'externalAgents': [{**selected, 'externalCanvas': False}]}, identity)
            except ValueError as exc:
                raise AppError(str(exc)) from None
        # An editor's empty argument list is equivalent to omitted arguments.
        # Keep the existing representation so a name-only edit retains identity.
        if 'args' not in previous and selected.get('args') == []:
            selected.pop('args')
        unknown = {key: value for key, value in previous.items()
                   if key not in _AGENT_FIELDS and key not in _LEGACY_IGNORED_FIELDS}
        rows[index] = {**unknown, **selected}
    try:
        saved = config if recovered else save_server_config(service.data_dir, {**config, 'externalAgents': rows})
    except OSError:
        raise AppError('The host could not save external agent settings. Check its configuration storage.', 500) from None
    if getattr(service, 'server_config', None) is None:
        service.server_config = saved
    else:
        service.server_config['externalAgents'] = saved['externalAgents']
    if previous is not None and not recovered:
        removed = action == 'externalAgents.remove'
        updated = None if removed else rows[index]
        prev_canvas = previous.get('externalCanvas') is not False
        next_canvas = updated is not None and updated.get('externalCanvas') is not False
        canvas_changed = removed or prev_canvas != next_canvas
        instance_changed = removed or previous.get('instanceId') != updated.get('instanceId')
        if canvas_changed or instance_changed:
            ext = getattr(service, 'external_conversations', None)
            if ext is not None:
                ext.handle_endpoint_token_revocation(
                    identity, canvas=canvas_changed or instance_changed,
                    room_context=instance_changed, removed=removed,
                )
            else:
                canvas = getattr(service, 'external_canvas', None)
                if canvas is not None:
                    canvas.revoke_participant(identity)
                if instance_changed:
                    room_context = getattr(service, 'room_context', None)
                    if room_context is not None:
                        room_context.revoke_participant(identity)
    return {**catalog(service), **({'savedId': identity} if selected is not None else {}),
            **({'recovered': True} if recovered else {})}


async def discover_instance(service, args, origin, authority, admission_check):
    from .external_instance import discover
    if origin not in {'ui', 'user'}:
        raise AppError('Instance enrollment must be initiated by the user in Settings.', 403)
    async with service.lock:
        if admission_check:
            admission_check()
        service.configuration_authority.check(authority)
    result = await discover(args)
    async with service.lock:
        if admission_check:
            admission_check()
        service.configuration_authority.check(authority)
        if args.get('save'):
            if result['blockers']:
                raise AppError('Resolve the reported Instance bridge prerequisites before saving.', 409)
            previous = next((row for row in _rows(_config(service))
                             if row.get('id') == result['entry']['id']), None)
            if previous is not None and previous != result['entry']:
                raise AppError('This external agent already exists; inspect its current settings before editing it.', 409)
            if previous is None:
                mutate(service, 'externalAgents.save', {'agent': result['entry']})
            result['saved'] = True
    # Like get, this is a private Settings response, never a shared command receipt.
    return {'accepted': True, 'result': result, 'effects': []}
