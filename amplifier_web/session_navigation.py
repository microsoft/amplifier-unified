"""Conversation navigation distinguishes worker ancestry from independent forks."""

AUTONOMOUS_HANDOFF_ORIGINS = frozenset({'agent', 'system'})
HANDOFF_MODES = frozenset({'full', 'direct', 'review'})
HANDOFF_ORIGINS = frozenset({'ui', 'user', 'agent', 'system'})
HANDOFF_INTENTS = frozenset({'autonomous', 'user_directed'})


def valid_token(value, *, max_length=200):
    if not (isinstance(value, str) and bool(value.strip()) and len(value) <= max_length):
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def valid_handoff_provenance(provenance):
    """Validate bounded host-retained handoff provenance without raising on bad shapes."""
    if not isinstance(provenance, dict):
        return False
    mode = provenance.get('mode')
    origin = provenance.get('origin')
    intent = provenance.get('intent')
    return bool(
        all(valid_token(provenance.get(key)) for key in ('sessionId', 'requestId', 'createCommandId'))
        and isinstance(mode, str) and mode in HANDOFF_MODES
        and isinstance(origin, str) and origin in HANDOFF_ORIGINS
        and isinstance(intent, str) and intent in HANDOFF_INTENTS
    )


def is_top_level(session):
    kind = session.get('sessionKind')
    if kind in {'root', 'worker', 'internal'}:
        return kind == 'root'
    # Older web forks keep a parent link for navigation but execute as roots.
    if session.get('forkTranscript') or session.get('editOrigin'):
        return True
    # Compatibility while an existing native index receives classification.
    # UI parentId alone denotes fork lineage and must never hide a conversation.
    return not bool(session.get('nativeParentId'))


def is_autonomous_handoff(session):
    """Positive host-retained evidence that a root was started autonomously."""
    provenance = session.get('handoffProvenance')
    return bool(
        valid_handoff_provenance(provenance)
        and provenance['mode'] == 'full'
        and provenance['origin'] in AUTONOMOUS_HANDOFF_ORIGINS
        and provenance['intent'] == 'autonomous'
    )


def valid_scheduled_origin(origin, session_id):
    """Validate bounded host-retained scheduled origin without raising on bad shapes."""
    if not (isinstance(origin, dict)
            and valid_token(session_id)
            and all(valid_token(origin.get(key)) for key in ('sessionId', 'scheduleId', 'runId'))
            and origin['sessionId'] != session_id):
        return False
    from .scheduled_destinations import destination_session_id
    return session_id == destination_session_id(origin['runId'])


def is_agent_created(session):
    """Positive host-retained creation evidence, not ancestry or selection."""
    if not is_top_level(session):
        return False
    if session.get('agentCreated') is True:
        return True
    collaboration = session.get('collaboration')
    if (isinstance(collaboration, dict)
            and all(isinstance(collaboration.get(key), str) and collaboration[key].strip()
                    for key in ('creatorSessionId', 'requestId'))):
        return True
    if valid_scheduled_origin(session.get('scheduledOrigin'), session.get('id')):
        return True
    return is_autonomous_handoff(session)
