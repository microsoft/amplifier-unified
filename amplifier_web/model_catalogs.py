"""One shared model inventory; conversation rows carry connection references."""


def references(session, control):
    rows = list((session.get('runtimeReport') or {}).get('provider_choices', []))
    for name in ('configuration.catalog', 'configuration.providers'):
        rows.extend((control.get(name) or {}).get('providers', []))
    return {row['sharedCatalogKey'] for row in rows if row.get('sharedCatalogKey')}


def project(state, *, settings=False, runtime=False):
    """All clients observe the same inventories, including closed/stopped chats.

    Model options are configuration, not historical conversation bodies. Do not
    tie capability availability to picker visibility or browser demand.
    """
    setup = state.get('setup')
    if isinstance(setup, dict):
        state['setup'] = {key: value for key, value in setup.items()
                          if key not in {'models', 'modelCatalogs', 'providerCatalogs'}}


def retain(service, incoming):
    """Keep current configured references and genuinely mounted active references."""
    state = service._state
    keys = set(incoming)
    for roster in getattr(getattr(service, 'management', None), 'catalog_rosters', {}).values():
        keys.update(roster)
    keys.update(row['sharedCatalogKey'] for row in state.get('setup', {}).get('providers', [])
                if row.get('enabled', True) and row.get('sharedCatalogKey'))
    index = service.projections.sessions(state)
    for sid in index.active:
        session = index.by_id[sid]
        keys.update(row['sharedCatalogKey'] for row in (session.get('runtimeReport') or {}).get('provider_choices', [])
                    if row.get('sharedCatalogKey'))
    return keys
