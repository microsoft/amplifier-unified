"""Conversation navigation distinguishes worker ancestry from independent forks."""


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


def is_agent_created(session):
    """Positive host-retained creation evidence, not ancestry or selection."""
    collaboration = session.get('collaboration')
    return bool(is_top_level(session) and isinstance(collaboration, dict)
                and all(isinstance(collaboration.get(key), str) and collaboration[key].strip()
                        for key in ('creatorSessionId', 'requestId')))


def display_creator(session):
    """Positive focused-display provenance; legacy Recent keeps its old rule."""
    if not is_top_level(session):
        return None
    if is_agent_created(session):
        return session['collaboration']['creatorSessionId']
    creation = session.get('threadCreation') or {}
    if creation.get('origin') in {'agent', 'system'} and all(
            isinstance(creation.get(key), str) and creation[key].strip()
            for key in ('creatorSessionId', 'requestId')):
        return creation['creatorSessionId']
    scheduled = session.get('scheduledOrigin') or {}
    if all(isinstance(scheduled.get(key), str) and scheduled[key].strip()
           for key in ('sessionId','scheduleId','runId')):
        return scheduled['sessionId']
    return None
