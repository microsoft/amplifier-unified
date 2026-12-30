"""Primary and participating agents for chat rows, from saved metadata only.

Sources are the conversation record (external agent, stored primary agent,
recorded bundle, saved worker roster) and indexed child-session metadata
(parent links plus the recorded agent name). Transcripts and event logs are
never opened, and neither the global default bundle nor a model name is ever
used to guess an identity.
"""
import json
from pathlib import PurePosixPath

from .bundle_selection import BUNDLE_LABELS
from .host.config import PRECONFIGURED_BUNDLES
from .session_files import project_slug
from .session_identity import native_id
from .session_navigation import is_top_level

DEFAULT_AGENTS = frozenset({'work', 'amplifier'})
MAX_PARTICIPANTS = 20
MAX_FILTER_LENGTH = 200
# Placeholders the runtime writes when it did not record an agent name.
_UNNAMED = frozenset({'', 'worker', 'delegated work', 'resumed', 'unknown'})
# Scalar record facts a summary reads. Reading them never loads a cold body.
_RECORD_KEYS = ('externalAgent', 'primaryAgent', 'bundle', 'recordedBundle', 'workers', 'agentRoster',
                'historyManaged', 'historyReadOnlyReason', 'nativeAvailable', 'agentName', 'agent_name',
                'nativeIdentity', 'runtimeSessionId', 'sessionKind')


def _get(row, key):
    # dict.get: a ColdRecord must not load retired workers for a list query.
    return dict.get(row, key) if isinstance(row, dict) else None


def _text(value):
    return (value.strip()[:200] or None) if isinstance(value, str) else None


def _agent(value):
    name = _text(value)
    return None if name is None or name.casefold() in _UNNAMED else name


def record_agent(row):
    """The agent recorded for one child session, never inferred from its title."""
    return _agent(_get(row, 'agentName')) or _agent(_get(row, 'agent_name'))


def normalize_filter(value):
    return value.strip()[:MAX_FILTER_LENGTH] if isinstance(value, str) else ''


def matches(terms, agent_filter):
    """Exact, case-insensitive ID or label match, as the bundled client does."""
    target = agent_filter.casefold()
    return any(term.casefold() == target for term in terms)


def roster(workers, prior=None):
    """Compact ``[[run, agent name or None], ...]`` evidence from worker rows.

    Only child-session rows prove that an agent ran. Job rows are queued tool
    calls (the delegated child has its own row), so they are not counted.
    """
    runs = {}
    for run, name in prior or ():
        runs[run] = runs.get(run) or name
    for row in workers or ():
        if not isinstance(row, dict) or row.get('kind') == 'job':
            continue
        # ``id`` is the child run; the runtime's ``sessionId`` is the root chat.
        run = row.get('id')
        if run:
            # Only a session row's ``name`` is the agent; others may carry a title.
            keys = ('agentName', 'agent_name', 'agent', *(('name',) if row.get('kind') == 'session' else ()))
            name = next((value for key in keys if (value := _agent(row.get(key)))), None)
            runs[str(run)] = name or runs.get(str(run))
    return [[run, name] for run, name in runs.items()] or None


def _humanize(identity):
    part = identity.rsplit(':', 1)[-1].rstrip('/').rsplit('/', 1)[-1]
    words = part.replace('_', ' ').replace('-', ' ').split()
    return ' '.join(word[:1].upper() + word[1:] for word in words) or identity


def _agent_label(identity):
    return 'Amplifier' if identity.casefold() in DEFAULT_AGENTS else _humanize(identity)


def catalog_labels(state):
    """Display names of the configured bundle catalog, when it has been read."""
    rows = state.get('registeredBundles')
    return {row['name']: row['label'][:200] for row in rows if isinstance(row, dict)
            and isinstance(row.get('name'), str) and isinstance(row.get('label'), str)
            and row['label'].strip() and row['label'] != row['name']} if isinstance(rows, list) else {}


def _bundle(reference, labels):
    name = _text(reference.removeprefix('bundle:')) if isinstance(reference, str) else None
    if not name or name.casefold() == 'unknown':
        return None
    if '://' in name or name.startswith(('/', '.', '~')) or '\\' in name:
        known = next((key for key, source in PRECONFIGURED_BUNDLES.items() if source == reference), None)
        if known is None:
            # Never surface a source address or local path as an identity.
            source = reference.replace('\\', '/')
            path = (source.split('#subdirectory=', 1)[1] if '#subdirectory=' in source
                    else source.split('#', 1)[0].split('?', 1)[0].rstrip('/').split('@')[0])
            part = PurePosixPath(path)
            stem = part.name
            for suffix in ('.md', '.yaml', '.yml', '.git'):
                stem = stem.removesuffix(suffix)
            known = part.parent.name if stem == 'bundle' and part.parent.name else stem
        name = _text(known)
        if not name:
            return None
    if name.casefold() in DEFAULT_AGENTS:
        label = 'Amplifier'
    else:
        label = labels.get(name) or (BUNDLE_LABELS.get(name) or (None,))[0] or _humanize(name)
    return {'id': name, 'label': label[:200]}


def _external_entry(binding):
    identity = _text(_get(binding, 'id'))
    if identity is None:
        return None
    return {'id': 'external:' + identity, 'label': _text(binding.get('label')) or _humanize(identity)}


def _external_ran(binding):
    # A connected session or a non-idle status is evidence; roster membership is not.
    return bool(binding.get('sessionId')) or binding.get('status') not in (None, 'idle')


def _primary(record, labels):
    stored = _get(record, 'primaryAgent')
    if isinstance(stored, str) and _agent(stored):
        return {'id': _agent(stored), 'label': _agent_label(_agent(stored))}
    if isinstance(stored, dict) and _agent(stored.get('id')):
        identity = _agent(stored['id'])
        return {'id': identity, 'label': _text(stored.get('label')) or _agent_label(identity)}
    if _get(record, 'sessionKind') == 'worker':
        # A child's bundle is its parent's; its own identity is the agent name.
        name = record_agent(record)
        return {'id': name, 'label': _agent_label(name)} if name and name.casefold() != 'self' else None
    # CLI-originated rows may carry the app default as their resumable bundle,
    # so only the bundle their own metadata recorded identifies them.
    return _bundle(_get(record, 'recordedBundle' if _get(record, 'historyManaged') else 'bundle'), labels)


def build(record, children=(), labels=None):
    """Return ``(agentSummary, search terms)`` for one record and its child runs."""
    labels = labels or {}
    evidence = {}
    for run, name in [*(roster(_get(record, 'workers'), _get(record, 'agentRoster')) or ()), *children]:
        evidence[run] = evidence.get(run) or name
    found = {}  # casefold ID -> [ID, label, count]
    external = _get(record, 'externalAgent')
    if isinstance(external, dict):
        room = external.get('participants')
        primary = None if isinstance(room, list) else _external_entry(external)
        for binding in room if isinstance(room, list) else ():
            entry = _external_entry(binding) if isinstance(binding, dict) else None
            if entry and _external_ran(binding):
                found[entry['id'].casefold()] = [entry['id'], entry['label'], 1]
    else:
        primary = _primary(record, labels)
    for name in evidence.values():
        # ``self`` delegation is the primary agent running again.
        if name and name.casefold() != 'self':
            entry = found.setdefault(name.casefold(), [name, _agent_label(name), 0])
            entry[2] += 1
    primary_keys = {primary['id'].casefold(), primary['label'].casefold()} if primary else set()
    others = {key: entry for key, entry in found.items() if key not in primary_keys}
    taken = [entry[1].casefold() for entry in others.values()] + list(primary_keys)
    participants = sorted(
        ({'id': identity, 'label': identity if taken.count(label.casefold()) > 1 else label, 'count': count}
         for identity, label, count in others.values()),
        key=lambda row: (-row['count'], row['label'].casefold(), row['id']))
    if any(name is None for name in evidence.values()):
        known = False
    elif evidence or isinstance(external, dict):
        known = True
    else:
        # Without a recorded identity, or for a read-only history, an empty
        # list would claim more than the saved metadata knows.
        known = bool(primary and not _get(record, 'historyReadOnlyReason')
                     and _get(record, 'nativeAvailable') is not False)
    summary = {'primary': primary, 'participants': participants[:MAX_PARTICIPANTS], 'participantsKnown': known,
               'nonDefault': bool(participants or primary and not primary_keys & DEFAULT_AGENTS)}
    terms = dict.fromkeys(entry[key] for entry in ([primary] if primary else []) + participants
                          for key in ('id', 'label'))
    return summary, tuple(terms)


def observation_fact(row):
    """Local record inputs whose change must refresh cached chat pages."""
    fact = []
    external = _get(row, 'externalAgent')
    if isinstance(external, dict):
        bindings = external.get('participants')
        fact.append(['external', [[item.get('id'), item.get('label'), _external_ran(item)]
                                  for item in (bindings if isinstance(bindings, list) else [external])
                                  if isinstance(item, dict)]])
    if _get(row, 'primaryAgent'):
        fact.append(['primary', _get(row, 'primaryAgent')])
    # Native-owned bundle changes already advance the native catalog revision.
    if not _get(row, 'historyManaged') and _get(row, 'bundle'):
        fact.append(['bundle', _get(row, 'bundle')])
    runs = _get(row, 'agentRoster') or roster(_get(row, 'workers'))
    if runs:
        fact.append(['runs', sorted(runs, key=lambda run: run[0])])
    return fact


def _match_children(parents, candidates):
    """Assign ``(run, parent, native parent, project, workspace, name)`` rows.

    ``parents`` maps a public ID to ``(aliases, project, workspace)``. An exact
    app parent wins; native parent IDs stay scoped to their project.
    """
    aliases = {}
    for key, (names, _, _) in parents.items():
        for alias in names:
            aliases.setdefault(alias, []).append(key)
    result = {}
    for run, parent, native_parent, project, workspace, name in candidates:
        targets = {parent} if parent in parents else set()
        for key in aliases.get(native_parent, ()):
            _, parent_project, parent_workspace = parents[key]
            if (project == parent_project if project and parent_project else workspace == parent_workspace):
                targets.add(key)
        for key in targets:
            if run not in parents[key][0]:
                runs = result.setdefault(key, {})
                runs[run] = runs.get(run) or name
    return {key: list(runs.items()) for key, runs in result.items()}


def _aliases(identity, *rows):
    return {value for value in (identity, *rows) if isinstance(value, str) and value}


def _directory_children(directory, parents):
    """Indexed child rows of exactly these parents; no summary of another chat."""
    from .history_directory import COLUMNS
    if not parents:
        return {}
    keys = json.dumps(sorted(parents))
    native_keys = json.dumps(sorted({alias for names, _, _ in parents.values() for alias in names}))
    candidates = []
    position = {name: COLUMNS.index(name) for name in (
        'native_id', 'native_project', 'workspace', 'parent_id', 'native_parent_id', 'session_kind', 'summary')}
    wanted_keys, wanted_native = set(json.loads(keys)), set(json.loads(native_keys))
    for row in directory._live_values.values():
        if row[position['session_kind']] == 'worker' and (
                row[position['parent_id']] in wanted_keys or row[position['native_parent_id']] in wanted_native):
            candidates.append((row[position['native_id']], row[position['parent_id']], row[position['native_parent_id']],
                               row[position['native_project']], row[position['workspace']],
                               record_agent(json.loads(row[position['summary']]))))
    for column, values in (('parent_id', keys), ('native_parent_id', native_keys)):
        # +session_kind keeps the parent index, not a whole-library kind scan.
        for run, parent, native_parent, project, workspace, first, second in directory.db.execute(
                "SELECT native_id,parent_id,native_parent_id,native_project,workspace,"
                "json_extract(summary,'$.agentName'),json_extract(summary,'$.agent_name') FROM history_local_rows "
                f"WHERE +session_kind='worker' AND {column} IN (SELECT value FROM json_each(?))", (values,)):
            candidates.append((run, parent, native_parent, project, workspace, _agent(first) or _agent(second)))
    if directory._native_path:
        for run, native_parent, project, workspace, name in directory.db.execute(
                "SELECT identity,parent_id,project,workspace_path,json_extract(value,'$.agentName') "
                "FROM history_native.native_rows WHERE namespace=? AND parent_id IN (SELECT value FROM json_each(?)) "
                "AND +kind='worker'", (directory._native_namespace, native_keys)):
            candidates.append((run, None, native_parent, project, workspace, _agent(name)))
    return _match_children(parents, candidates)


def _native_records(directory, identities):
    """Recorded facts of native-owned chats, keyed by (project, identity)."""
    if not identities or not directory._native_path:
        return {}
    result = {}
    for project, identity, raw in directory.db.execute(
            "SELECT project,identity,json_extract(value,'$.bundle','$.readOnlyReason','$.agentName') "
            "FROM history_native.native_rows WHERE namespace=? AND identity IN (SELECT value FROM json_each(?))",
            (directory._native_namespace, json.dumps(sorted(set(identities))))):
        bundle, reason, name = json.loads(raw)
        result[project, identity] = {'recordedBundle': bundle, 'historyReadOnlyReason': reason, 'agentName': name}
    return result


def directory_summaries(directory, rows, labels):
    """Summaries for directory query rows, without admitting or decoding chats.

    Rows need ``id, native_id, native_project, workspace, source`` and
    ``history_managed``; ``session_kind`` defaults to a root chat.
    """
    from .history_directory import COLUMNS
    rows = list(rows)
    records = {}
    local = [row['id'] for row in rows if row['source'] != 'native']
    summary_position = COLUMNS.index('summary')
    for identity in local:
        live = directory._live_values.get(identity)
        if live is not None:
            saved = json.loads(live[summary_position])
            records[identity] = {key: saved.get(key) for key in _RECORD_KEYS}
    missing = [identity for identity in local if identity not in records]
    if missing:
        paths = ','.join(f"'$.{key}'" for key in _RECORD_KEYS)
        for identity, raw in directory.db.execute(
                f'SELECT id,json_extract(summary,{paths}) FROM history_local_rows '
                'WHERE id IN (SELECT value FROM json_each(?))', (json.dumps(missing),)):
            records[identity] = dict(zip(_RECORD_KEYS, json.loads(raw)))
    native = _native_records(directory, [row['native_id'] for row in rows
                                         if row['source'] == 'native' or row['history_managed']])
    parents = {}
    for row in rows:
        record = records.setdefault(row['id'], {})
        if row['source'] == 'native' or row['history_managed']:
            record['historyManaged'] = True
            record.update(native.get((row['native_project'], row['native_id']), {}))
        record['sessionKind'] = row['session_kind'] if 'session_kind' in row else 'root'
        parents[row['id']] = (_aliases(row['id'], row['native_id'], record.get('nativeIdentity'),
                                       record.get('runtimeSessionId')), row['native_project'], row['workspace'])
    children = _directory_children(directory, parents)
    return {row['id']: build(records[row['id']], children.get(row['id'], ()), labels) for row in rows}


def directory_matches(directory, sql, params, labels, predicates):
    """IDs among the root chats of CTE ``agent_candidates`` that satisfy each term predicate.

    Unadmitted native history can be very large, and only its recorded bundle
    and child agent names identify agents. Those have few distinct values, so
    decide each value once and leave row selection to SQLite. App-owned records
    use the full derivation.
    """
    cursor = directory.db.execute(sql + " SELECT id,native_id,native_project,workspace,source,history_managed "
                                  "FROM agent_candidates WHERE source!='native'", params)
    names = [column[0] for column in cursor.description]
    owned = directory_summaries(directory, [dict(zip(names, row)) for row in cursor.fetchall()], labels)
    results = [{identity for identity, (_, terms) in owned.items() if predicate(terms)} for predicate in predicates]
    if not directory._native_path:
        return results
    namespace = directory._native_namespace
    distinct = ('SELECT DISTINCT json_extract(value,?) FROM history_native.native_rows '
                'WHERE namespace=? AND kind=?')
    bundles = [value for value, in directory.db.execute(distinct, ('$.bundle', namespace, 'root')) if value]
    agents = [value for value, in directory.db.execute(distinct, ('$.agentName', namespace, 'worker'))
              if _agent(value) and value.casefold() != 'self']
    for predicate, result in zip(predicates, results):
        matched_bundles = [value for value in bundles
                           if predicate(build({'historyManaged': True, 'recordedBundle': value}, labels=labels)[1])]
        matched_agents = [value for value in agents if predicate((value, _agent_label(_agent(value))))]
        if not matched_bundles and not matched_agents:
            continue
        keys = ('SELECT project,{} FROM history_native.native_rows WHERE namespace=? AND kind=? '
                'AND json_extract(value,?) IN (SELECT value FROM json_each(?))')
        query = (sql + " SELECT id FROM agent_candidates WHERE source='native' AND ("
                 f"(native_project,native_id) IN ({keys.format('identity')}) OR "
                 f"(native_project,native_id) IN ({keys.format('parent_id')}))")
        result.update(identity for identity, in directory.db.execute(query, (
            *params, namespace, 'root', '$.bundle', json.dumps(matched_bundles),
            namespace, 'worker', '$.agentName', json.dumps(matched_agents))))
    return results


def summaries(state, rows, *, sessions=None, directory=None):
    """``{id: (agentSummary, terms)}`` for admitted conversation records.

    ``sessions`` supplies resident child records (all of them by default);
    ``directory`` adds indexed children that are not resident.
    """
    rows = list(rows)
    labels = catalog_labels(state)
    parents = {}
    for row in rows:
        workspace = _get(row, 'workspace')
        project = _get(row, 'nativeProject') or (project_slug(workspace) if workspace and directory else None)
        parents[row['id']] = (_aliases(row['id'], _get(row, 'nativeIdentity'), _get(row, 'runtimeSessionId')),
                              project, workspace)
    children = _match_children(parents, (
        (native_id(child), _get(child, 'parentId'), _get(child, 'nativeParentId'), _get(child, 'nativeProject'),
         _get(child, 'workspace'), record_agent(child))
        for child in (state.get('sessions', ()) if sessions is None else sessions)
        if _get(child, 'sessionKind') != 'internal' and not is_top_level(child)))
    indexed, native = {}, {}
    if directory is not None:
        indexed = _directory_children(directory, parents)
        native = _native_records(directory, [native_id(row) for row in rows
                                             if _get(row, 'historyManaged') and 'recordedBundle' not in row])
    result = {}
    for row in rows:
        runs = {}
        for run, name in [*children.get(row['id'], ()), *indexed.get(row['id'], ())]:
            runs[run] = runs.get(run) or name
        record = {key: _get(row, key) for key in _RECORD_KEYS}
        if _get(row, 'historyManaged') and 'recordedBundle' not in row:
            saved = native.get((parents[row['id']][1], native_id(row)), {})
            record['recordedBundle'] = saved.get('recordedBundle')
        result[row['id']] = build(record, runs.items(), labels)
    return result
