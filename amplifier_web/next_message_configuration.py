"""Host-owned next-message intent; native bundle conversion stays in the worker."""
from __future__ import annotations

import copy


def definitions(schema, string):
    from .new_chat import SELECTION
    value = schema({'sessionId': string(200), 'expectedRevision': {'type': 'integer', 'minimum': 0},
        'bundle': {**string(2000), 'minLength': 1}, 'selection': SELECTION,
        'resetModel': {'type': 'boolean'}, 'onlyIfAvoidable': {'const': True}, 'restorePreviousInputId': {**string(200), 'minLength': 1},
        'restorePreviousGenerationId': {**string(200), 'minLength': 1}}, ['sessionId', 'expectedRevision'])
    restore_fields = ['restorePreviousInputId', 'restorePreviousGenerationId']
    value['oneOf'] = [
        {'required': restore_fields,
         'not': {'anyOf': [{'required': [key]} for key in ('bundle', 'selection', 'resetModel')]}},
        {'not': {'anyOf': [{'required': [key]} for key in (*restore_fields, 'onlyIfAvoidable')]},
         'anyOf': [{'required': ['bundle']}, {'required': ['selection']}]},
    ]
    return {
        'conversation.configure': ('Save an explicitly targeted conversation’s Next message bundle/model choices without preparing a worker. '
            'Current authenticated Full root operators may target other registered own chats. '
            'expectedRevision is nextMessageRevision, not the app revision. Saved is not mounted; application is validated on genuine input.', value),
        'conversation.configuration': ('Read only saved bundle/model choices, nextMessageRevision, configuration hold category and retained pending operation identity/revision for an explicit chat. '
            'No runtime demand or history hydration. Private plan, authority, draft and conversation history are not returned.',
            schema({'sessionId': string(200)}, ['sessionId'])),
    }


def target(session):
    # Native discovery can omit placement defaults; keyed admission supplies
    # them after restart. Compare effective placement, not that representation.
    # Never resolve against today's filesystem or renew the saved revision.
    return {'workspace': session.get('workspace'),
            'workingDirectory': session.get('workingDirectory') or session.get('workspace'),
            'executionRevision': 0 if session.get('executionRevision') is None else session['executionRevision']}


def saved_fork_choice(session, message):
    """Old local forks inherited model options, never the host's account binding.

    All writers of that binding on an existing fork save the selected options as
    part of the same choice. A verified digest upgrade requires an existing key.
    A transferred session intentionally drops it. The worker still checks its
    native fork metadata, current model options and the actual mounted account.
    """
    parent = session.get('parentId')
    fork = session.get('forkTranscript')
    if not parent or not isinstance(fork, dict) or fork.get('sourceSessionId') != parent:
        return None
    selection = session.get('selection')
    revision = session.get('nextMessageRevision', 0)
    if (parent == session['id']
            or session.get('runtimeSessionId') != session['id'] or session.get('nativeIdentity') != session['id']
            or not session.get('modelConnectionKey') or not isinstance(selection, dict)
            or not selection.get('instance') or not selection.get('model') or type(revision) is not int or revision < 0
            or session.get('pendingModelSelection') or session.get('pendingBundleSelection') or session.get('portabilityOrigin')
            or message.get('inputOrigin') not in {'ui', 'user'} or message.get('role') != 'user'
            or message.get('steering') or message.get('handoffOrigin')):
        return None
    return {'sessionId': session['id'], 'parentId': parent, 'revision': revision, 'selection': selection}


def pending_input(service, session):
    """Use existing admission evidence, never load retired display payloads."""
    from .execution import LIVE_PHASES, voice_usage_turns
    generation = session.get('collaborationGeneration') or {}
    if generation.get('id') and not generation.get('terminal'):
        return True
    # Ordinary input is not a new execution turn until the native owner says so.
    # Its existing message still protects preparation without a command receipt.
    from .message_delivery import sending_input
    if sending_input(session):
        return True
    # Voice, question and scheduled input retain their execution-turn evidence.
    # ColdDisplay retains the same pending-work fact with its exact body ref.
    reference = dict.get(session, '_coldFields', {}).get('execution')
    owner = getattr(session, '_working_execution', None)
    if owner is None and not dict.__contains__(session, 'execution') and reference is not None:
        if reference.get('pendingWork') is not False:
            return True  # Legacy/unknown is not proof that input has settled.
    else:
        tree = owner.current if owner is not None else dict.get(session, 'execution', {})
        voice_turns = voice_usage_turns(tree)
        # The call owns its duration/response receipts independently of manager
        # work. A spoken input's manager turn still blocks configuration.
        if any(turn.get('phase') in LIVE_PHASES and turn['id'] not in voice_turns
               for turn in tree.get('turns', [])):
            return True
    # Keep original admission receipts authoritative even if presentation
    # status has become ready before delivery is acknowledged.
    return service.db.execute("""SELECT 1 FROM commands
        WHERE json_extract(receipt,'$.sessionId')=?
        AND json_extract(receipt,'$.inputId') IS NOT NULL
        AND json_extract(receipt,'$.delivery')='sending' LIMIT 1""", (session['id'],)).fetchone() is not None


def save(service, args, authority=None):
    """Under the normal host commit lock and command dedup, with no await."""
    from .errors import AppError
    from .new_chat import selection
    session = service._session(args['sessionId'], hydrate=False)
    revision = session.get('nextMessageRevision', 0)
    if args['expectedRevision'] != revision:
        raise AppError('Next message settings changed. Review the current choices before saving again.', 409)
    manager = service.management
    pending = session.get('pendingConfiguration', {})
    if (session.get('configurationBusy') or session.get('configurationOperationFence') or manager.unresolved_configuration(session)
            or pending.get('phase') in {'queued', 'applying'}):
        raise AppError('Resolve the existing configuration operation before changing Next message settings.', 409)
    # This is durable future intent, not a worker mutation. Live manager/child
    # work and pending delivery must retain their own captured settings, status,
    # ownership and Stop fences while a user edits the NEXT message.
    if session.get('ownership', {}).get('status') in {'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'}:
        raise AppError('This conversation is owned elsewhere. Continue here before changing its settings.', 409)
    if session.get('historyReadOnlyReason'):
        raise AppError(session['historyReadOnlyReason'], 409)
    if session.get('sessionKind', 'root') != 'root':
        raise AppError('Worker and internal sessions retain their original configuration.', 409)
    if 'restorePreviousInputId' in args:
        from .turn_model_settings import avoidable, restore
        if args.get('onlyIfAvoidable') and not avoidable(service, session):
            raise AppError('These settings no longer avoid preparing history. Review the current choices.', 409)
        return restore(service, session, args['restorePreviousInputId'], args['restorePreviousGenerationId'], authority,
                       keep_independent_edits=args.get('onlyIfAvoidable', False))
    selected = selection(args['selection']) if 'selection' in args else None
    if 'selection' in args and not selected:
        raise AppError('Choose a provider and model.', 400)
    if args.get('resetModel') and ('bundle' not in args or selected):
        raise AppError('Choose either an explicit model or the new bundle’s default model.', 400)
    bundle = args.get('bundle', '').strip()
    if 'bundle' in args and not bundle:
        raise AppError('Choose a bundle.', 400)
    if 'previousTurnSettings' in session:
        session['previousTurnSettings'].pop('restorePending', None)
    if 'bundle' in args:
        if (bundle == session.get('bundle') and not args.get('resetModel')
                and not pending_input(service, session)
                and session.get('status') not in {'starting', 'working', 'running', 'busy', 'stopping'}):
            session.pop('pendingBundleSelection', None)
        else:
            session['pendingBundleSelection'] = {'bundle': bundle, 'resetModel': args.get('resetModel', False),
                'authority': copy.deepcopy(authority), 'target': target(session)}
        if args.get('resetModel'):
            session.pop('pendingModelSelection', None)
            session.pop('modelConnectionKey', None)
            session.pop('inheritedSelection', None)
            session['selection'] = None
        session.pop('bundlePreview', None)
    if selected is not None:
        from .provider_catalog import configured_binding
        binding = configured_binding(service.data_dir, session['workspace'], selected['instance'],
            global_only=session.get('location',{}).get('kind')=='managed')
        previous = (session.get('previousTurnSettings') or {}).get('selection', {})
        private = session.get('_previousTurnBinding')
        if private and all(previous.get(k) == selected.get(k) for k in ('instance', 'model')):
            if previous.get('effort') != selected.get('effort'):
                private['retainedSelection'] = selected.copy()
            else:
                private.pop('retainedSelection', None)
        session['modelConnectionKey'] = binding
        session['selection'] = copy.deepcopy(selected)
        session.pop('inheritedSelection', None)
        session['pendingModelSelection'] = copy.deepcopy(selected)
        # An explicit model chosen after a bundle-default choice supersedes the
        # reset, without borrowing or renewing the original bundle authority.
        if session.get('pendingBundleSelection'):
            session['pendingBundleSelection']['resetModel'] = False
    session['nextMessageRevision'] = revision + 1
    # Native discovery indexes are rebuildable and omit local future intent.
    # Saving settings adopts only its app view; native history remains canonical.
    session['historyManaged'] = False
    if authority and 'operatorConfiguration' in authority and ('selection' in args or args.get('resetModel')):
        session['pendingChoiceAuthority'] = copy.deepcopy(authority)
    elif 'selection' in args or args.get('resetModel'):
        session.pop('pendingChoiceAuthority', None)
    session.pop('nextMessageError', None)
    session.pop('nextMessageFailure', None)
    session['nextMessageStatus'] = 'saved'
    if session.get('previousTurnSettings'):
        from .turn_model_settings import avoidable
        session['previousTurnSettings']['canAvoidHistoryPreparation'] = avoidable(service, session)
    return {'revision': revision + 1, 'status': 'saved', 'applies': 'next-message', 'mounted': False}


def bind(service, runtime):
    """Only host code supplies this callback. It never crosses the worker wire."""
    if callable(getattr(runtime, 'bind_input_configuration', None)):
        async def prepare_input(session):
            # Stay inside RuntimeManager's owned preparation task, including
            # projection/copy failures. The original Send snapshot stays full.
            return await prepare(service, _startup_inputs(session), frozen=True)
        runtime.bind_input_configuration(prepare_input)


def _startup_inputs(session):
    """Private startup inputs; prepare() detaches their shared graph once."""
    value = {key: session[key] for key in (
        'id', 'workspace', 'workingDirectory', 'executionRevision',
        'interruptionRevision', 'nextMessageRevision', 'configurationPendingRevision',
        'runtimeSessionId', 'nativeIdentity', 'location', 'bundle', 'selection',
        'inheritedSelection',
        'pendingModelSelection', 'modelConnectionKey', 'pendingBundleSelection',
        'pendingChoiceAuthority', 'replaceSavedSelection', 'bundleReplacement', 'forkContext',
    ) if key in session}
    # Ordinary startup restores native history. A fork explicitly supplies its
    # captured messages through the existing startup path.
    if session.get('forkContext'):
        value['messages'] = session.get('messages', [])
    return value


def guard_for(service, captured, *, frozen=False):
    from .runtime import RuntimePreparationStopped, RuntimeStartupError
    sid = captured['id']
    revision = captured.get('nextMessageRevision', 0)
    interruption = captured.get('interruptionRevision', 0)
    configuration_revision = service.state.get('configurationRevision', 0)
    placement = target(captured)
    bundle = copy.deepcopy(captured.get('pendingBundleSelection'))
    def check():
        current = service._session(sid, hydrate=False)
        if current.get('interruptionRevision', 0) != interruption or current.get('status') in {'stopping', 'stopped'}:
            raise RuntimePreparationStopped('Preparation was stopped before your message was sent.')
        if target(current) != placement or (not frozen and current.get('nextMessageRevision', 0) != revision):
            raise RuntimeStartupError('Next message settings or execution placement changed. No input was sent.')
        if service.state.get('configurationRevision', 0) != configuration_revision:
            raise RuntimeStartupError('Connection settings changed during input preparation. No input was sent.')
        if current.get('configurationOperationFence') or (service.management and service.management.unresolved_configuration(current)):
            raise RuntimeStartupError('The original configuration operation is unresolved. No input was sent.')
        if current.get('fileAccessPending'):
            raise RuntimeStartupError('File permissions are awaiting application. No input was sent.')
        if service.assignments.blocked(current):
            raise RuntimeStartupError('The assignment is stopped. No input was sent.')
        if bundle:
            if not isinstance(bundle.get('target'), dict) or target(bundle['target']) != placement:
                raise ValueError('The saved bundle target moved. Choose its settings again.')
            try:
                service.configuration_authority.check(bundle.get('authority'))
            except Exception as exc:
                raise RuntimeStartupError('The saved bundle authority changed. No input was sent.') from exc
        if captured.get('pendingChoiceAuthority'):
            try:
                service.configuration_authority.check(captured['pendingChoiceAuthority'])
            except Exception as exc:
                raise RuntimeStartupError('The saved model authority changed. No input was sent.') from exc
    return check


async def prepare(service, captured, *, frozen=False):
    """Resolve on genuine input, without mounting the old bundle for validation.

    Return a startup snapshot and a synchronous guard checked by RuntimeManager
    after all waits and immediately before native input admission.
    """
    from .draft_defaults import resolve_defaults
    from .runtime import RuntimePreparationStopped, RuntimeStartupError
    session = copy.deepcopy(captured)
    # Runtime input already captured its choice before awaiting preparation.
    # Later edits are for a later message; Stop, placement, account/configuration
    # authority changes still invalidate this attempt.
    check = guard_for(service, captured, frozen=frozen)
    pending = session.get('pendingBundleSelection')
    selection = session.get('pendingModelSelection')
    failure = None
    try:
        check()
        bound_selection = selection or session.get('selection')
        if session.get('modelConnectionKey') and bound_selection:
            from .provider_catalog import configured_binding, retained_conversation_binding
            # Adopt only an exact previous-algorithm digest of TODAY's selected
            # connection. No guesses about historical flags/credentials, no saved
            # data rewrite. The actual mounted connection still gates admission.
            if selection:
                current_binding = configured_binding(service.data_dir, session['workspace'], bound_selection['instance'],
                    global_only=session.get('location', {}).get('kind') == 'managed',
                    saved=session['modelConnectionKey'])
            else:
                current_binding = retained_conversation_binding(service.data_dir, session['workspace'],
                    session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id'],
                    bound_selection['instance'], session['modelConnectionKey'],
                    global_only=session.get('location', {}).get('kind') == 'managed')
            if not current_binding:
                raise ValueError('The saved provider is unavailable. Choose an available connection.')
            session['modelConnectionKey'] = current_binding
        if pending:
            checked = await resolve_defaults(service.data_dir, session['workspace'], pending['bundle'],
                session_id=session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id'],
                replacement={'selection': session.get('selection'), 'replaceSavedSelection': True,
                    'workingDirectory': session.get('workingDirectory')},
                runtime_session=session)
            check()
            if not checked.get('modelCompatible') and not pending.get('resetModel'):
                failure = {'code': 'incompatible-model', 'bundle': pending['bundle']}
                raise ValueError('The saved model connection is not available in this bundle. Choose a compatible model or explicitly use the bundle default.')
            session['bundleReplacement'] = {**checked, 'resetModel': pending.get('resetModel', False),
                'replaceSavedSelection': True, 'deferred': True}
            session['bundle'] = pending['bundle']
            # The previous bundle's inherited pin must not reach the new one.
            session.pop('inheritedSelection', None)
            selection = checked.get('selection')
            if pending.get('resetModel'):
                session.pop('pendingModelSelection', None)
                session.pop('selection', None)
                selection = None
            elif selection:
                session['selection'] = copy.deepcopy(selection)
                session['pendingModelSelection'] = copy.deepcopy(selection)
        # Listing informs capabilities, not model entitlement. Hidden/manual
        # exact IDs remain intent; account binding still gates native admission.
        if selection:
            resolved = await resolve_defaults(service.data_dir, session['workspace'], session.get('bundle'),
                service.state['settings'].get('appBundle'),
                session_id=session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id'],
                catalog=True, desired_bundle=bool(pending),
                instance=selection['instance'], selected_only=True,
                cache_only=not selection.get('effort'),
                catalog_cache=service.management.provider_catalog,
                global_only=session.get('location', {}).get('kind') == 'managed')
            check()
            validate_selection(selection, resolved)
            provider = next(row for row in resolved['providers'] if row['id']==selection['instance'])
            expected = session.get('modelConnectionKey')
            if expected and expected != provider.get('connectionKey'):
                raise ValueError('The configured connection changed after this choice was saved. Review the connection and save the model again.')
            session['modelConnectionKey'] = provider.get('connectionKey')
        if pending:
            # Existing warm ownership must settle before fresh-process bundle
            # replacement. A cold conversation has nothing to retire.
            if session['id'] in getattr(service.runtime, 'workers', {}):
                await service.runtime.stop(session['id'], reason='configuration')
                check()
        return session, check
    except RuntimePreparationStopped:
        raise
    except Exception as exc:
        async with service.lock:
            current = service._session(session['id'], hydrate=False)
            if current.get('nextMessageRevision', 0) == session.get('nextMessageRevision', 0):
                current['nextMessageStatus'] = 'not-applied'
                current['nextMessageError'] = str(exc) if isinstance(exc, ValueError) else 'Could not validate Next message settings. Your choices are kept.'
                if failure:
                    current['nextMessageFailure'] = failure
                service._publish_changes(sessions={session['id']})
        raise RuntimeStartupError('Next message settings were not applied. No input was sent. Your choices are kept.') from exc


def validate_selection(selected, catalog):
    provider = next((row for row in catalog.get('providers', []) if row['id'] == selected['instance']), None)
    if provider is None:
        raise ValueError('The saved provider is unavailable. Choose an available connection.')
    entry = catalog.get('catalogs', {}).get(provider.get('sharedCatalogKey'), {})
    if provider.get('config', {}).get('chat_enabled') is False:
        raise ValueError('This connection is not enabled for chat.')
    # A recommendation filter (even a successful empty list) is not rejection
    # by the provider. An explicit model/deployment ID remains intent, never an
    # invented catalog row or an entitlement claim; invocation still validates
    # credentials, endpoint, mounted connection and the provider's response.
    metadata = entry.get('metadata') or {}
    if selected.get('effort'):
        from .provider_catalog import model_request_efforts
        exact_efforts = model_request_efforts(entry, selected.get('model'), provider)
        if exact_efforts is not None:
            allowed = [row.get('value') if isinstance(row, dict) else row for row in exact_efforts]
            if selected['effort'] not in allowed:
                raise ValueError('The saved reasoning effort is unavailable for this model.')
        elif isinstance(metadata.get('configSchema', {}).get('fields'), list):
            import re
            schema = entry.get('metadata', {}).get('configSchema', {})
            config = {'model': selected['model'], 'default_model': selected['model']}
            def shown(field):
                for key, expected in (field.get('show_when') or {}).items():
                    actual, value = str(config.get(key, '')).lower(), str(expected).lower()
                    if value.startswith('matches:'):
                        try:
                            if re.search(str(expected)[8:], actual, re.I) is None:
                                return False
                        except re.error:
                            return False
                        continue
                    matched = False
                    for prefix, predicate in (
                            ('not_contains:', lambda v: v not in actual), ('contains:', lambda v: v in actual),
                            ('not_startswith:', lambda v: not actual.startswith(v)), ('startswith:', lambda v: actual.startswith(v))):
                        if value.startswith(prefix):
                            if not predicate(value[len(prefix):]):
                                return False
                            matched = True
                            break
                    if not matched and actual != value:
                        return False
                return True
            field = next((field for field in schema.get('fields', [])
                if field.get('id') == 'reasoning_effort' and shown(field)), None)
            choices = field.get('choices', []) if field else []
            if choices and selected['effort'] not in [row.get('value') if isinstance(row, dict) else row for row in choices]:
                raise ValueError('The saved reasoning effort is unavailable for this model.')


def applied(session, payload):
    """Exact revision acknowledgment cannot clear a newer A→B→A choice."""
    revision = payload.get('revision')
    if type(revision) is not int or revision > session.get('nextMessageRevision', 0):
        return
    pending = session.get('pendingBundleSelection')
    if (revision == session.get('nextMessageRevision', 0)
            and pending and pending['bundle'] != payload.get('bundle')):
        return
    transition = payload.get('bindingTransition')
    if transition and revision == session.get('nextMessageRevision', 0):
        selected = session.get('pendingModelSelection') or session.get('selection') or {}
        if (session.get('modelConnectionKey') == transition['previous']
                and selected.get('instance') == transition['instance']):
            # Only the host's guarded, mounted-verification receipt promotes
            # this one proven digest. Newer choices and saved plans are untouched.
            session['modelConnectionKey'] = transition['current']
    if payload.get('bindingOnly'):
        return
    if revision <= session.get('appliedConfigurationRevision', -1):
        return
    # A slow earlier mount may finish after the user saves a future choice.
    # Record its actual root, without clearing or relabelling that newer intent.
    if payload.get('bundle'):
        session['bundle'] = payload['bundle']
    session['appliedConfigurationRevision'] = revision
    if revision != session.get('nextMessageRevision', 0):
        return
    if pending:
        session['bundle'] = pending['bundle']
        session.pop('pendingBundleSelection', None)
        session.pop('bundlePreview', None)
        # The mounted replacement saved its own pin beside the chat.
        session.pop('inheritedSelection', None)
    session.pop('pendingModelSelection', None)
    session.pop('pendingChoiceAuthority', None)
    session['nextMessageStatus'] = 'applied'
    session.pop('nextMessageError', None)
    session.pop('nextMessageFailure', None)
