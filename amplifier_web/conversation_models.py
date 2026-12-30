"""Conversation model browsing never starts a session or reads its transcript."""
import asyncio
import copy


def bind_runtime(service):
    bind = getattr(service.runtime, 'bind_configuration_revision', None)
    if callable(bind):
        bind(lambda: service.state.get('configurationRevision', 0))


def reported_selection(service, session):
    """Only a report prepared from current settings can update next-input defaults."""
    if (session.get('runtimeReportConfigurationRevision', 0) != service.state.get('configurationRevision', 0)
            or session.get('configurationPending') or session.get('configurationBusy')
            or session.get('pendingBundleSelection')):
        return None
    return session.get('runtimeReport', {}).get('effective_selection')


def accept_report(service, session, payload):
    """Reduce a host-observed report under the service lock, including warmup."""
    owner = payload.get('runtimeOwnerId')
    if owner is not None:
        row = getattr(service.runtime, 'workers', {}).get(session['id'], {})
        if (row.get('runtimeOwnerId') != owner or row.get('closing')
                or row['process'].returncode is not None):
            return
    session['runtimeReport'] = payload['report']
    session['runtimeReportConfigurationRevision'] = payload.get('configurationRevision', 0)
    if payload['report'].get('root_bundle'):
        session['bundle'] = payload['report']['root_bundle']
    effective = reported_selection(service, session)
    session['_inheritedTracked'] = True
    from .participant_capabilities import capabilities_for
    if (effective and capabilities_for(session).bundle_config and session.get('sessionKind', 'root') == 'root'
            and not session.get('selection') and not session.get('pendingModelSelection')
            and not payload['report'].get('selection')):
        # A current mounted report is what this chat now inherits.
        from .new_chat import normalize_inherited_selection
        established = normalize_inherited_selection(effective)
        if established:
            session['inheritedSelection'] = established
    if effective:
        selected = session.get('pendingModelSelection') or session.get('selection')
        for key in ('configuration.catalog', 'configuration.providers'):
            catalog = service.state.get('runtimeControl', {}).get(session['id'], {}).get(key)
            if (catalog is not None
                    and catalog.get('configurationRevision', 0) == service.state.get('configurationRevision', 0)
                    and catalog.get('nextMessageRevision', 0) == session.get('nextMessageRevision', 0)):
                catalog['effective'] = copy.deepcopy(selected or effective)


def publish_catalogs(management, entries):
    from .model_catalogs import retain
    target = management.service.state.setdefault('modelCatalogs', {})
    keep = retain(management.service, entries)
    changed = any(target.get(key) != value for key, value in entries.items())
    target.update(entries)
    for key in list(target):
        if key not in keep:
            target.pop(key)
            changed = True
    return changed


def _catalog_observation(service, session):
    # Keep the authoritative row alive across awaits. A bundle switch replaces
    # it without changing saved-settings or next-message revisions.
    control = service.state.setdefault('runtimeControl', {}).setdefault(session['id'], {})
    return control, (service.state.get('configurationRevision', 0),
                     session.get('nextMessageRevision', 0), session.get('interruptionRevision', 0))


def _same_catalog_observation(left, right):
    return left[0] is right[0] and left[1] == right[1]


async def browse(management, session, *, refresh=False, instance=None, include_history=True):
    from .draft_defaults import resolve_defaults
    service = management.service
    sid = session['id']
    observed = _catalog_observation(service, session)
    control, (revision, desired_revision, _) = observed
    pending_bundle = copy.deepcopy(session.get('pendingBundleSelection'))
    # One configured roster and one host-owned single flight, regardless of
    # which conversation or Settings surface requested it. No runtime startup.
    result = await resolve_defaults(service.data_dir, session['workspace'], pending_bundle['bundle'] if pending_bundle else session.get('bundle'),
        service.state['settings'].get('appBundle'), session_id=session.get('runtimeSessionId') or session.get('nativeIdentity') or sid,
        catalog=True, refresh=False, instance=instance, cache_only=True, catalog_cache=management.provider_catalog,
        desired_bundle=bool(pending_bundle), global_only=session.get('location',{}).get('kind')=='managed')
    if result.get('providers') and not (session.get('pendingModelSelection') or session.get('selection') or reported_selection(service, session) or result.get('effective')):
        # Ordinary display/refresh must not prepare a whole bundle just to
        # fill a default label. Native reports and saved intent remain the
        # evidence; genuine input resolves the actual bundle selection.
        result.update(defaultError='The bundle default will be resolved when you send. You can choose an explicit connection and model now.')
    entries = result.pop('catalogs', {})
    roster = {
        row['sharedCatalogKey'] for row in result.get('providers', []) if row.get('sharedCatalogKey')}
    from .provider_catalog import conversation_bindings
    result['connectionScope'] = 'global' if session.get('location',{}).get('kind')=='managed' else 'workspace'
    result['connectionBindings'] = conversation_bindings(service.data_dir, session['workspace'],
        session.get('runtimeSessionId') or session.get('nativeIdentity') or sid, result.get('providers', []),
        global_only=session.get('location',{}).get('kind')=='managed')
    from .next_message_impact import impact, observation, prior_request
    archived = None
    if include_history and '_lastPromptUsage' not in session:
        archived = await asyncio.to_thread(prior_request, service.data_dir, session)
    async with service.lock:
        current = service._session(sid, hydrate=False)
        if not _same_catalog_observation(observed, _catalog_observation(service, current)):
            return
        selection = current.get('selection') if 'selection' in current else result.get('selection')
        from .new_chat import establish_inherited
        inherited = None if selection else establish_inherited(service.data_dir, current)
        result.update(effective=current.get('pendingModelSelection') or selection or reported_selection(service, current) or inherited or result.get('effective', {}),
                      pinned=bool(selection), phase='ready', configurationRevision=revision,
                      nextMessageRevision=desired_revision)
        browse_scope = (current['workspace'], current.get('location', {}).get('kind') == 'managed')
        if hasattr(management, '_advance_roster_generation'):
            management._advance_roster_generation(browse_scope)
        management.catalog_rosters[browse_scope] = roster
        if archived and '_lastPromptUsage' not in current:
            from .next_message_impact import context_summary
            current['_lastPromptUsage'] = observation(archived)
            current['lastRequestContext'] = context_summary(current['_lastPromptUsage'])
        mounted = (current.get('runtimeReport') or {}).get('provider_choices', ())
        hint = impact(current.get('_lastPromptUsage'), result.get('providers', ()), mounted)
        # Compute the hint from current metadata, then publish references only.
        for row in result.get('providers', []):
            row.pop('info', None)
        hint_changed = current.get('nextMessageImpact') != hint
        if hint_changed:
            current['nextMessageImpact'] = hint
        changed = hint_changed or control.get('configuration.catalog') != result
        control['configuration.catalog'] = result
        # The lists were copied from the shared cache before this read waited
        # for the history read and for the lock. A load can end in that time,
        # and its owner publishes the result once. The cache owns every list
        # except the sign-in notice, so publish what it holds now: an earlier
        # copy must not replace a list that has since loaded, failed or gone.
        from .provider_catalog import model_key
        for key, entry in entries.items():
            if entry.get('phase') != 'invalidated':
                entries[key] = management.provider_catalog.entry(model_key(key))
        catalog_changed = publish_catalogs(management, entries)
        if changed or catalog_changed:
            service._publish_changes(sessions={sid} if changed else set(),
                                     globals={'modelCatalogs'} if catalog_changed else set())


async def select(management, session, requested):
    from .new_chat import selection
    service = management.service
    selected = selection(requested)
    if not selected:
        raise ValueError('Choose a provider and model')
    async with service.lock:
        current = service._session(session['id'], hydrate=False)
        if not management.configuration_idle(current):
            raise ValueError('Finish active work before changing this conversation model')
        # Validation of mounted capabilities and compaction happens on Send.
        # Persist the explicit intent before touching any worker.
        from .provider_catalog import configured_binding
        binding = configured_binding(service.data_dir,current['workspace'],selected['instance'],
            global_only=current.get('location',{}).get('kind')=='managed')
        # A failed delete raises before anything about this chat changes.
        from .new_chat import clear_inherited_selection
        runtime_id = current.get('runtimeSessionId') or current.get('nativeIdentity') or current['id']
        clear_inherited_selection(service.data_dir, runtime_id)
        current['modelConnectionKey'] = binding
        current['selection'] = copy.deepcopy(selected)
        current.pop('inheritedSelection', None)
        current['pendingModelSelection'] = copy.deepcopy(selected)
        current.pop('pendingChoiceAuthority', None)  # Independent owner choice supersedes peer model intent.
        current['nextMessageRevision'] = current.get('nextMessageRevision', 0) + 1
        current['nextMessageStatus'] = 'saved'
        current.pop('nextMessageError', None)
        current.pop('nextMessageFailure', None)
        if current.get('pendingBundleSelection'):
            current['pendingBundleSelection']['resetModel'] = False
        control = service.state.setdefault('runtimeControl', {}).setdefault(current['id'], {})
        for key in ('configuration.catalog', 'configuration.providers'):
            if key in control:
                control[key].update(effective=copy.deepcopy(selected), selection=copy.deepcopy(selected), pinned=True)
        service._publish_changes(sessions={current['id']})


async def request_browse(management, session, *, refresh=False, instance=None):
    """Coalesce passive observations of the latest control owner and revisions."""
    pending=getattr(management,'conversation_catalog_requests',None)
    if pending is None:
        pending=management.conversation_catalog_requests={}
    requested=getattr(management,'conversation_catalog_demand',None)
    if requested is None:
        requested=management.conversation_catalog_demand={}
    sid=session['id'];service=management.service
    def observation():
        return _catalog_observation(service, service._session(sid, hydrate=False))
    requested[sid]=observation()
    if sid in pending:
        return
    async def run():
        try:
            while True:
                current=observation()
                if requested[sid][1]!=current[1]:
                    break  # Changed settings/Stop need a new passive demand.
                observed=requested[sid]=current
                try:
                    await browse(management,service._session(sid, hydrate=False))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A failed obsolete read cannot poison a replacement row,
                    # even when its contents and all three revisions are equal.
                    async with service.lock:
                        if (_same_catalog_observation(observed, requested[sid])
                                and _same_catalog_observation(observed, observation())):
                            control,(revision,desired_revision,_)=observed
                            previous=control.get('configuration.catalog',{})
                            retained=previous if (previous.get('configurationRevision')==revision
                                and previous.get('nextMessageRevision',0)==desired_revision) else {}
                            control['configuration.catalog']=dict(retained,phase='error',
                                configurationRevision=revision,nextMessageRevision=desired_revision,
                                error='Could not read model settings. Your selection is preserved. Try again.')
                            service._publish_changes(sessions={sid})
                # A still-valid demand follows a replacement even without a
                # second request. Revision invalidation and current errors end.
                current=observation()
                if requested[sid][1]!=current[1]:
                    break
                requested[sid]=current
                if _same_catalog_observation(observed, current):
                    break
        finally:
            pending.pop(sid,None)
            requested.pop(sid,None)
    task=asyncio.create_task(run());pending[sid]=task
    service.tasks.add(task);task.add_done_callback(service.tasks.discard)
