"""User-owned standing access policy, outside repository and model settings.

The host and native workers resolve the same exact policy and source records.
Mode changes never start a turn or replay an old operation.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def execution_id(session):
    # Match RuntimeManager.start; history aliases can differ from the live root.
    from .conversation_participants import native_execution_id
    return native_execution_id(session) or session['id']


def keys(workspace, session_id):
    workspace = str(Path(workspace).expanduser().resolve())
    return {scope: 'access-policy:' + digest(value) for scope, value in (
        ('session', ['session', workspace, session_id]), ('workspace', ['workspace', workspace]), ('app', ['app']))}


def external_agent_key(external_agent_id):
    return 'access-policy:' + digest(['externalAgent', external_agent_id])


def _direct_external_agent_id(session):
    from .shared_conversation import is_shared
    if not isinstance(session, dict) or is_shared(session):
        return None
    external = session.get('externalAgent')
    if (isinstance(external, dict) and isinstance(external.get('id'), str)
            and external['id'] and not external.get('participants')):
        return external['id']
    return None


def _configured_external_endpoint(service, external_agent_id):
    from .acp_participant import endpoint
    from .deployment import load_server_config
    config = getattr(service, 'server_config', None)
    if config is None:
        config = load_server_config(service.data_dir)
    if not isinstance(config, dict) or not isinstance(config.get('externalAgents'), list):
        return None
    try:
        return endpoint(config, external_agent_id)
    except (ValueError, TypeError, AttributeError):
        return None


def _external_agent_record(db, external_agent_id):
    row = db.execute('SELECT receipt FROM commands WHERE id=?',
                     (external_agent_key(external_agent_id),)).fetchone()
    return json.loads(row[0])['result'] if row else None


def _external_agent_state(db, external_agent_id, current_fingerprint):
    raw = _external_agent_record(db, external_agent_id)
    if raw is None:
        return ({'mode': 'inherit', 'revision': 0},
                'inherit',
                'unconfigured' if current_fingerprint is None else 'default')
    record = dict(raw)
    if record.get('mode') != 'full':
        return record, 'inherit', 'unconfigured' if current_fingerprint is None else 'default'
    if current_fingerprint is None:
        return record, 'inherit', 'unconfigured'
    if record.get('endpointFingerprint') != current_fingerprint:
        return record, 'inherit', 'stale'
    return record, 'full', 'active'


def _records(db, workspace, session_id, *, global_only=False):
    records = {}
    for scope, identity in keys(workspace, session_id).items():
        if global_only and scope != 'app':
            continue
        row = db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()
        records[scope] = json.loads(row[0])['result'] if row else {'mode': 'inherit', 'revision': 0}
    return records


def _owner(db, identity):
    """Project one committed owner, without following cold history references."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone():
        return None
    row = db.execute("""SELECT id, json_extract(value,'$.workspace'),
        coalesce(json_extract(value,'$.runtimeSessionId'),json_extract(value,'$.nativeIdentity'),id),
        json_extract(value,'$.collaboration.creatorSessionId'),json_extract(value,'$.collaboration.requestId'),
        json_extract(value,'$.scheduledOrigin.sessionId'),json_extract(value,'$.scheduledOrigin.scheduleId'),
        json_extract(value,'$.scheduledOrigin.runId'),coalesce(json_extract(value,'$.interruptionRevision'),0),
        json_extract(value,'$.handoffOrigin'),json_extract(value,'$."$viewPayload"')
        FROM state_records WHERE kind='session' AND id=? AND value!='null'""", (identity,)).fetchone()
    if not row or not isinstance(row[1], str):
        return None
    owner = dict(zip(('id', 'workspace', 'nativeId', 'creator', 'request', 'scheduler', 'schedule', 'run', 'interruption'), row))
    if row[9] is not None:
        try:
            owner['handoff'] = json.loads(row[9]) if isinstance(row[9], str) else row[9]
        except ValueError:
            owner['handoff'] = {'invalid': row[9]}
    if row[10] is None:
        return owner
    # The manifest's exact immutable resource owns the saved view. Its mutable
    # view.json presentation can be newer than the committed transaction.
    from .resource_files import detach, read_detached
    try:
        reference = json.loads(row[10])
        if not isinstance(reference, dict) or not isinstance(reference.get('$resource'), str):
            raise ValueError('The saved access-policy reference is invalid.')
        saved = read_detached(detach(db, reference['$resource']))
        if not isinstance(saved, dict) or saved.get('id') != identity or not isinstance(saved.get('workspace'), str):
            raise ValueError('The saved access-policy owner is invalid.')
        creator, scheduler = saved.get('collaboration', {}), saved.get('scheduledOrigin', {})
        if not isinstance(creator, dict) or not isinstance(scheduler, dict):
            raise ValueError('The saved access-policy relationships are invalid.')
    except (OSError, ValueError):
        # Expected unavailable resource evidence is not permission revocation.
        # Retain its exact identity for diagnostics/revision, never use view.json.
        return {**owner, 'unavailable': row[10]}
    return {'id': identity, 'workspace': saved['workspace'],
            'nativeId': saved.get('runtimeSessionId') or saved.get('nativeIdentity') or identity,
            'creator': creator.get('creatorSessionId'), 'request': creator.get('requestId'),
            'scheduler': scheduler.get('sessionId'), 'schedule': scheduler.get('scheduleId'),
            'run': scheduler.get('runId'), 'interruption': saved.get('interruptionRevision', 0),
            'handoff': saved.get('handoffOrigin')}


def _native_owner(db, workspace, session_id, owner_session_id=None):
    """The directory locates aliases; only canonical records supply lineage."""
    owner = _owner(db, owner_session_id or session_id)
    if owner and owner['workspace'] == workspace and (owner['nativeId'] == session_id or owner.get('unavailable')):
        return owner
    if owner_session_id:
        return None  # A stale host identity is never a different owner's source.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='history_local_rows'").fetchone():
        return None
    matches = db.execute('SELECT id FROM history_local_rows WHERE native_id=? AND workspace=? LIMIT 2',
        (session_id, workspace)).fetchall()
    if len(matches) != 1:
        return None
    owner = _owner(db, matches[0][0])
    return owner if owner and owner['workspace'] == workspace and (owner['nativeId'] == session_id or owner.get('unavailable')) else None


def policy(db, workspace, session_id, *, global_only=False, owner_session_id=None):
    """Resolve standing choices without loading history or copying permission.

    A receiving chat's explicit choice is independent. Otherwise source chat
    choices follow the task ahead of broad defaults. An explicit destination
    workspace choice wins at a cross-workspace source edge.
    """
    workspace = str(Path(workspace).expanduser().resolve())
    original = records = _records(db, workspace, session_id, global_only=global_only)
    lineage, seen = [], set()
    owner = None
    while True:
        scope = next((key for key, row in records.items() if row['mode'] != 'inherit'), None)
        # Keep the existing revision for independent choices and ordinary roots,
        # including retained Full operations from before source inheritance.
        def result(mode=None, source=None):
            value = {'mode': mode or (records[scope]['mode'] if scope else 'ask'),
                     'source': source or ('inherited' if lineage and scope in {'session', 'workspace'} else scope or 'default'),
                     'revision': digest({'overrides': original, 'lineage': lineage}) if lineage else digest(original),
                     'overrides': original}
            return value
        def unavailable(reason):
            # A broken source cannot supply authority or erase the operator's
            # independently applicable receiving workspace/app preference.
            lineage.append({'unavailable': reason, 'owner': owner})
            return result(next((row['mode'] for row in original.values()
                                if row['mode'] != 'inherit'), 'ask'), 'unavailable')
        if global_only or scope == 'session':
            return result()
        if owner is None:
            owner = _native_owner(db, workspace, session_id, owner_session_id)
        if owner is None:
            return result()
        if owner.get('unavailable'):
            return unavailable('source payload unavailable')
        if owner['id'] in seen:
            return unavailable('cycle')
        seen.add(owner['id'])
        handoff = owner.get('handoff')
        if sum(bool(value) for value in (owner['creator'], owner['scheduler'], handoff)) > 1:
            return unavailable('ambiguous source')
        if handoff:
            # Only canonical creation writes this pointer. Require its exact
            # durable operation as well; a peer message cannot invent lineage.
            if (not isinstance(handoff, dict) or any(not isinstance(handoff.get(key), str) or not handoff[key]
                    for key in ('sessionId', 'requestId', 'createCommandId')) or not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='new_chat_handoffs'").fetchone()):
                return unavailable('missing handoff')
            relation = db.execute("""SELECT 1 FROM new_chat_handoffs WHERE id=? AND source=?
                AND json_extract(value,'$.mode')='full'
                AND json_extract(value,'$.targetSessionId')=?
                AND json_extract(value,'$.createCommandId')=?""",
                (handoff.get('requestId'), handoff.get('sessionId'), owner['id'], handoff.get('createCommandId'))).fetchone()
            if not relation:
                return unavailable('invalid handoff')
        source_id = owner['creator'] or owner['scheduler'] or (handoff or {}).get('sessionId')
        if not source_id:
            return result()
        source = _owner(db, source_id)
        edge = [owner['id'], owner['workspace'], owner['nativeId'],
                'commissioned' if owner['creator'] else 'handoff' if handoff else 'scheduled',
                source_id, owner['request'] if owner['creator'] else handoff if handoff else [owner['schedule'], owner['run']]]
        if source is None:
            lineage.append({'relationship': edge, 'source': None})
            return unavailable('missing source')
        if source['workspace'] != owner['workspace'] and records['workspace']['mode'] != 'inherit':
            return result(records['workspace']['mode'], 'inherited' if lineage else 'workspace')
        workspace, session_id = source['workspace'], source['nativeId']
        records = _records(db, workspace, session_id)
        # Source Stop invalidates a captured derived effect, while the saved
        # preference itself remains Full. Execution admission still owns Stop.
        lineage.append({'relationship': edge,
                        'source': [source['id'], workspace, session_id, source['interruption']],
                        'overrides': records})
        owner = source


def read_mode(home, workspace, session_id, *, owner_session_id=None):
    """Worker-side read: no app imports, scans, history loading or writes."""
    path = Path(home) / 'app.sqlite3'
    if not path.exists():
        return 'ask'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        from .storage_layout import check_storage_layout
        check_storage_layout(db)
        return policy(db, workspace, session_id, owner_session_id=owner_session_id)['mode']


FILE_KEYS = ('allowed_write_paths', 'denied_write_paths', 'allowed_read_paths', 'denied_read_paths')
SEARCH_KEYS = ('allowed_paths', 'denied_paths')


def policy_targets(row):
    config = row.setdefault('config', {})
    if row.get('module') == 'tool-search':
        return [(config, SEARCH_KEYS), *( (config.setdefault(name, {}), SEARCH_KEYS) for name in ('grep', 'glob'))]
    return [(config, FILE_KEYS)]


def walk_tools(bundle):
    def walk(rows, children):
        for row in rows:
            if isinstance(row, dict) and row.get('module') in {'tool-filesystem', 'tool-apply-patch', 'tool-image', 'tool-search'}:
                yield row
        from .host.components import agent_roster
        for child in agent_roster(children).values():
            if isinstance(child, dict):
                yield from walk(child.get('tools', []), child.get('agents', {}))
    return walk(bundle.tools, bundle.agents)


def restore_file_policy(bundle):
    """Restore only widened paths; retain later non-policy configuration edits."""
    for row in walk_tools(bundle):
        originals = row.get('config', {}).pop('_unified_access_base', None)
        if originals is not None:
            for (target, names), original in zip(policy_targets(row), originals):
                for name in names:
                    target.pop(name, None)
                target.update(original)


def full_file_policy(bundle):
    """Full access overrides saved file ceilings, without changing their source."""
    roots = list(os.listdrives()) if os.name == 'nt' and hasattr(os, 'listdrives') else [Path.cwd().anchor]
    for row in walk_tools(bundle):
        targets = policy_targets(row)
        row['config']['_unified_access_base'] = [
            {name: copy.deepcopy(target[name]) for name in names if name in target} for target, names in targets]
        for target, names in targets:
            if names == SEARCH_KEYS:
                target.update(allowed_paths=None, denied_paths=[])
            else:
                target.update(allowed_write_paths=roots, denied_write_paths=[], allowed_read_paths=None, denied_read_paths=[])
    return bundle


def definitions(schema, string):
    sid = {'sessionId': string(200)}
    ext = {'externalAgentId': {**string(100), 'minLength': 1}}
    return {
        'access.get': ('Read saved access mode and inherited defaults for a chat, an external agent, or the app. Passive.',
            schema({**sid, **ext, 'scope': {'enum': ['app', 'externalAgent']}}, [])),
        'access.set': ('User-only: save Ask when needed or Full access for this chat, workspace, or app, or Full access / Inherit for a configured external agent. Full access preauthorizes tool and configuration approvals; external-agent defaults apply only to direct user-originated turns for that exact endpoint and never start or replay work.',
            schema({**sid, **ext, 'scope': {'enum': ['session', 'externalAgent', 'workspace', 'app']},
                    'mode': {'enum': ['ask', 'full', 'inherit']}, 'expectedRevision': string(100)},
                   ['scope', 'mode', 'expectedRevision'])),
    }


class AccessMode:
    def __init__(self, service):
        self.service = service
        self._settling = {}
        self._settle_again = set()
        self.approval_timeout = 5

    def snapshot(self, session):
        return {'sessionId': session['id'], **policy(self.service.db, session['workspace'], execution_id(session), owner_session_id=session['id']),
                'fileAccessPending': bool(session.get('fileAccessPending'))}

    def full(self, session, revision=None):
        current = self.snapshot(session)
        return current['mode'] == 'full' and (revision is None or current['revision'] == revision)

    def external_agent_snapshot(self, external_agent_id):
        from .errors import AppError
        from .external_conversation import source_identity
        selected = _configured_external_endpoint(self.service, external_agent_id)
        current_fp = source_identity(selected) if selected is not None else None
        raw = _external_agent_record(self.service.db, external_agent_id)
        if selected is None and raw is None:
            raise AppError('This external agent is not configured on this host.', 404)
        record, effective_mode, status = _external_agent_state(self.service.db, external_agent_id, current_fp)
        app_record = _records(self.service.db, '/', '', global_only=True)['app']
        if effective_mode == 'full':
            mode, source = 'full', 'externalAgent'
        elif app_record['mode'] != 'inherit':
            mode, source = app_record['mode'], 'app'
        else:
            mode, source = 'ask', 'default'
        overrides = {'externalAgent': record, 'app': app_record}
        return {
            'externalAgentId': external_agent_id,
            'externalAgentStatus': status,
            'mode': mode,
            'source': source,
            'revision': digest({'externalAgentId': external_agent_id,
                                'endpointFingerprint': current_fp,
                                'overrides': overrides}),
            'overrides': overrides,
        }

    def external_approval_policy(self, session, *, human_origin=False, base=None):
        base = self.snapshot(session) if base is None else base
        agent_id = _direct_external_agent_id(session)
        if agent_id is None or not human_origin:
            return base
        from .external_conversation import _matches_saved_source, source_identity
        selected = _configured_external_endpoint(self.service, agent_id)
        current_fp = source_identity(selected) if selected is not None else None
        saved_source = session.get('_externalAgentSource')
        pinned = (session.get('_externalAgentPins') or {}).get(agent_id)
        enrolled = selected.get('instanceId') if selected is not None else None
        pin_verified = (
            not enrolled
            or pinned == enrolled
            or (isinstance(saved_source, dict) and saved_source.get('fingerprint') == current_fp)
        )
        saved_matches = (
            selected is not None
            and pin_verified
            and isinstance(saved_source, dict)
            and isinstance(saved_source.get('fingerprint'), str)
            and (not pinned or selected.get('instanceId') == pinned)
            and _matches_saved_source(selected, saved_source['fingerprint'])
        )
        record, effective_mode, status = _external_agent_state(self.service.db, agent_id, current_fp)
        if effective_mode == 'full' and not saved_matches:
            status = 'stale'
        active = effective_mode == 'full' and saved_matches
        if base['overrides']['session']['mode'] != 'inherit':
            mode, source = base['overrides']['session']['mode'], 'session'
        elif active:
            mode, source = 'full', 'externalAgent'
        else:
            mode, source = base['mode'], base['source']
        revision = (digest({'base': base['revision'], 'externalAgentId': agent_id, 'externalAgent': record})
                    if active else base['revision'])
        return {
            **base,
            'externalAgentId': agent_id,
            'externalAgentStatus': status,
            'mode': mode,
            'source': source,
            'revision': revision,
            'overrides': {**base['overrides'], 'externalAgent': record},
        }

    def external_approval_full(self, session, revision=None, *, human_origin=False):
        if self.full(session, revision):
            return True
        current = self.external_approval_policy(session, human_origin=human_origin)
        return current['mode'] == 'full' and (revision is None or current['revision'] == revision)

    def session_report(self, session, *, sanitize_external=False):
        if _direct_external_agent_id(session) is None:
            return self.snapshot(session)
        report = self.external_approval_policy(session, human_origin=True)
        if sanitize_external and 'externalAgent' in report.get('overrides', {}):
            report = copy.deepcopy(report)
            report['overrides']['externalAgent'].pop('endpointFingerprint', None)
            report['overrides']['externalAgent'].pop('commandId', None)
        return report

    def capture_full(self, session, origin):
        """Capture standing authority; effect owners retain their own facts.

        The caller supplies the resolved owner and eligible trusted origin.
        This creates no grant or store entry and never hydrates a conversation.
        Delayed effects check their retained revision, not a fresh capture.
        """
        current = self.snapshot(session)
        if current['mode'] != 'full':
            return None
        authority = {'origin': origin, 'sessionId': session['id'],
                     'accessRevision': current['revision']}
        from .collaboration import BINDING, PRINCIPAL
        if origin == 'agent' or PRINCIPAL.get() or BINDING.get():
            binding, active = self.service.collaboration.active_binding(session, allow_descendant=True)
            inputs = binding.get('_inputBindings', [])
            if (not isinstance(inputs, list)
                    or any(not isinstance(row, dict) or not isinstance(row.get('inputId'), str)
                           or row['inputId'] not in active.get('inputIds', []) for row in inputs)):
                from .errors import AppError
                raise AppError('Full access requires current admitted input bindings when supplied.', 403)
            # The native worker supplies every assigned input ID. Missing/empty
            # transport cannot prove an empty assignment or borrow later IDs.
            ids = [row['inputId'] for row in inputs]
            authority.update(runtimeSessionId=PRINCIPAL.get(), generationId=active['id'],
                             inputIds=ids, inputCoverage='complete' if ids else 'unavailable')
        return authority

    async def dispatch(self, action, args, origin, command_id, caller, *, admission_check=None, expected_revision=None):
        from .errors import AppError
        if action == 'access.set' and origin not in {'ui', 'user'}:
            raise AppError('Only the user can change access mode.', 403)
        has_session = bool(args.get('sessionId'))
        has_external = bool(args.get('externalAgentId'))
        req_scope = args.get('scope')
        external_only = req_scope == 'externalAgent'
        global_only = req_scope == 'app' and not has_session
        if external_only:
            if origin not in {'ui', 'user'}:
                raise AppError('Only the user can manage external agent access defaults.', 403)
            if has_session:
                raise AppError('Manage external agent access defaults with externalAgentId, without sessionId.', 400)
            if not has_external:
                raise AppError('Choose an externalAgentId for externalAgent access settings.', 400)
            if action == 'access.set' and args['mode'] == 'ask':
                raise AppError('External agent defaults support Full access or Inherit only.', 400)
        else:
            if has_external:
                raise AppError('externalAgentId is only used with scope externalAgent.', 400)
            if global_only and origin not in {'ui', 'user'}:
                raise AppError('Only the user can manage app-wide access defaults.', 403)
            if not global_only and not has_session:
                raise AppError('Choose a chat, an external agent, or the app-wide access settings.', 400)
        session = None if (global_only or external_only) else (
            self.service._session(args['sessionId']) if origin in {'ui', 'user'}
            else self.service.configuration_authority.source(args, origin, caller, allow_descendant=action == 'access.get'))
        def snapshot():
            if external_only:
                return self.external_agent_snapshot(args['externalAgentId'])
            if global_only:
                return policy(self.service.db, '/', '', global_only=True)
            return self.session_report(session, sanitize_external=origin not in {'ui', 'user'})
        if action == 'access.get':
            return {'accepted': True, 'result': snapshot()}
        identity = command_id or str(uuid.uuid4())
        fingerprint = digest([action, args, session['id'] if session else None])
        async with self.service.lock:
            previous = self.service.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (identity,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise AppError('This command ID was already used with different contents.', 409)
                return {**json.loads(previous[1]), 'duplicate': True}
            if admission_check is not None:
                admission_check()
            if expected_revision is not None and expected_revision != self.service.state['revision']:
                raise AppError('The app changed. Refresh its state and retry.', 409)
            if not global_only and not external_only:
                session = self.service._session(args['sessionId'])
            current = snapshot()
            if current['revision'] != args['expectedRevision']:
                raise AppError('Access settings changed. Reload them before saving.', 409)
            if external_only:
                ext_id = args['externalAgentId']
                fp = None
                if args['mode'] == 'full':
                    from .external_conversation import source_identity
                    selected = _configured_external_endpoint(self.service, ext_id)
                    if selected is None:
                        raise AppError('This external agent is not configured on this host.', 404)
                    fp = source_identity(selected)
                key = external_agent_key(ext_id)
                record = {'mode': args['mode'], 'revision': current['overrides']['externalAgent']['revision'] + 1,
                          'updatedAt': time.time(), 'approvedBy': 'user', 'commandId': identity,
                          **({'endpointFingerprint': fp} if fp is not None else {})}
            else:
                key = keys('/', '')['app'] if global_only else keys(session['workspace'], execution_id(session))[args['scope']]
                record = {'mode': args['mode'], 'revision': current['overrides'][args['scope']]['revision'] + 1,
                          'updatedAt': time.time(), 'approvedBy': 'user', 'commandId': identity}
            def _pair(row):
                base = self.snapshot(row)
                ext = self.external_approval_policy(row, human_origin=True, base=base) if _direct_external_agent_id(row) else base
                return base, ext
            affected = {row['id']: _pair(row) for row in self.service.state['sessions']}
            fields = ('fileAccessPending', 'configurationPending', 'configurationPendingRevision')
            before = {row['id']: {name: row[name] for name in fields if name in row}
                      for row in self.service.state['sessions']}
            self.service.db.commit()
            try:
                self.service.db.execute('INSERT OR REPLACE INTO commands VALUES(?,?,?)',
                    (key, 'host-access-policy', json.dumps({'commandAction': 'access.record', 'result': record})))
                from .participant_capabilities import capabilities_for
                changed = set()
                for row in self.service.state['sessions']:
                    after_base, after_ext = _pair(row)
                    before_base, before_ext = affected[row['id']]
                    if after_base['revision'] != before_base['revision'] or after_ext['revision'] != before_ext['revision']:
                        changed.add(row['id'])
                        if after_base['mode'] != before_base['mode'] and capabilities_for(row).native_runtime:
                            row.update(fileAccessPending=True, configurationPending=True,
                                configurationPendingRevision=row.get('configurationPendingRevision', 0) + 1)
                        if after_base['mode'] == 'full' or after_ext['mode'] == 'full':
                            self.service._task(self.settle(row['id']))
                receipt = {'accepted': True, 'commandAction': action, 'result': snapshot()}
                self.service.db.execute('INSERT INTO commands VALUES(?,?,?)', (identity, fingerprint, json.dumps(receipt)))
                self.service._publish_changes(sessions=changed or ({session['id']} if session else set()))
            except BaseException:
                self.service.db.rollback()
                if not self.service.db.execute('SELECT 1 FROM commands WHERE id=?', (identity,)).fetchone():
                    for row in self.service.state['sessions']:
                        for name in fields:
                            row.pop(name, None)
                        row.update(before[row['id']])
                raise
        for sid in changed:
            await self.service.refresh_configuration(sid)
        return receipt

    async def settle(self, sid, *, wait=False):
        """Retry only resolution of the exact live waiter, never its operation."""
        if sid in self._settling:
            if wait:
                error = await asyncio.shield(self._settling[sid])
                if error is not None:
                    raise error
            else:
                self._settle_again.add(sid)
            return
        settled = self._settling[sid] = asyncio.get_running_loop().create_future()
        error = None
        try:
            attempt = 0
            while True:
                self._settle_again.discard(sid)
                retry = await self._settle_once(sid)
                if sid in self._settle_again:
                    continue
                if not retry or attempt >= 2:
                    return
                attempt += 1
                await asyncio.sleep(.25)
        except BaseException as exc:
            error = exc
            raise
        finally:
            self._settling.pop(sid, None)
            settled.set_result(error)

    async def _settle_once(self, sid):
        async with self.service.lock:
            session = self.service._session(sid)
            session_full = self.full(session)
            ext_full = self.external_approval_full(session, human_origin=True)
            if not session_full and not ext_full:
                return False
            revision = self.snapshot(session)['revision']
            interruption = session.get('interruptionRevision', 0)
            replies = []
            external_replies = []
            external_before = []
            authority = self.service.configuration_authority
            for approval in session.get('approvals', []):
                if (approval.get('status') != 'pending' or approval.get('resolutionReason')
                        or approval.get('requiresHuman') is True):
                    continue
                identity = approval['id']
                if approval.get('source') == 'external':
                    current_waiter = self.service.external_conversations.approvals.pending.get(identity)
                    if current_waiter is None:
                        continue
                    if session_full:
                        ext_revision = revision
                    else:
                        human_origin = bool(getattr(current_waiter[2], 'human_origin', False))
                        ext_policy = self.external_approval_policy(session, human_origin=human_origin)
                        if ext_policy['mode'] != 'full':
                            continue
                        ext_revision = ext_policy['revision']
                    external_before.append((approval, copy.deepcopy(approval)))
                    reply = self.service.external_conversations.approvals.allow_once(
                        session, approval, access_revision=ext_revision)
                    if reply:
                        external_replies.append(reply)
                    continue
                if not session_full:
                    continue
                if identity.startswith('capability:'):
                    grant = authority.record(identity)
                    if grant not in authority.eligible(session):
                        continue
                    if grant['status'] != 'active' or grant.get('accessRevision') != revision:
                        grant.update(status='active', revision=grant['revision'] + 1,
                            approvedBy='full-access', accessRevision=revision, decidedAt=time.time())
                        authority.save(grant)
                    if grant.get('nativeWait'):
                        replies.append((identity, 'allow'))
                    else:
                        approval['status'] = 'allow'
                else:
                    options = approval.get('options', [])
                    if (not isinstance(options, list) or not options
                            or any(not isinstance(value, str) for value in options)
                            or not set(options).issubset({'allow', 'deny', 'approve', 'reject'})):
                        continue
                    decision = next((value for value in ('allow', 'approve') if value in options), None)
                    if not decision:
                        continue
                    replies.append((identity, decision))
                approval.update(approvedBy='full-access', accessRevision=revision)
            if external_replies:
                external_tasks = self.service.external_conversations.approvals.commit_full(
                    session, external_replies, external_before)
            else:
                self.service._publish_changes(sessions={sid})
                external_tasks = []
        for task in external_tasks:
            await asyncio.shield(task)
        respond = getattr(self.service.runtime, 'approval', None)
        if not callable(respond):
            return False
        retry = False
        for identity, decision in replies:
            if not self.full(session, revision) or interruption != session.get('interruptionRevision', 0):
                return False
            error = None
            try:
                await asyncio.wait_for(respond(sid, identity, decision), self.approval_timeout)
            except (RuntimeError, ValueError, KeyError, OSError, TimeoutError):
                error = 'The saved Full access decision has not been acknowledged by the worker. It may already have arrived. No operation was replayed.'
                retry = True
            async with self.service.lock:
                approval = next((row for row in session.get('approvals', []) if row['id'] == identity), None)
                if approval and approval['status'] == 'pending':
                    if error:
                        approval['deliveryError'] = error
                    else:
                        approval.update(status=decision)
                        approval.pop('deliveryError', None)
                    self.service._publish_changes(sessions={sid})
                    self.service.ink_overlay.notify_approval(sid)
        return retry
