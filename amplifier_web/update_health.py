"""Current update projection owned by UpdateManager, not a second incident ledger.

Qualification is observed at owner boundaries, never by a renderer. Old attempt
receipts remain facts about those attempts; current health does not resolve them.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time

from .update_diagnostics import RUNTIME_SOURCE_REASONS, failure_guidance

DETERMINISTIC = RUNTIME_SOURCE_REASONS - {'runtime-source-changed'} | {
    'host-component-conflict', 'missing-configured-environment', 'incompatible-conversation-loop'}

# Pre-replacement application staging phases that never modify the running host.
# Deliberately excludes same-revision optional feature installation phases
# (`host-dependency-extras`, `host-components-record`, `candidate-dependencies`)
# and all replacement/restart phases (`replacement-*`, `service-*`).
_CANDIDATE_STAGING_PHASES = frozenset({
    'stage',
    'host-components',
    'candidate-artifact', 'candidate-install', 'candidate-probe', 'candidate-version',
    'candidate-components', 'candidate-components-record', 'candidate-capabilities',
    'candidate-record', 'candidate-components-recheck',
    'target-discovery', 'restart-capability', 'activation-validation',
    'bootstrap-artifact-compatibility',
})


def _hex40(value):
    return value if isinstance(value, str) and re.fullmatch('[a-f0-9]{40}', value) else None


def _version_tuple(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', value.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def superseded_application_failure(state, failure, *, evidence=None, packaged=False):
    """True when a failed pre-replacement app staging attempt is superseded by the running host.

    Never clears uncertain replacements, pending restarts, interrupted states,
    same-revision optional-feature failures (`candidate-dependencies`, feature
    install attempts, or `featureResults` errors), live same-revision update
    offers, unknown candidate targets on a different revision, or genuine
    failures targeting a newer application version. Diagnostic history remains
    immutable and inspectable.
    """
    if (state.get('phase') != 'error'
            or any(state.get(key) for key in ('pendingReplacement', 'pendingRestart', 'pendingApp', 'pendingRelease'))
            or not isinstance(failure, dict)
            or failure.get('kind') != 'application'
            or failure.get('status') != 'failed'
            or failure.get('phase') not in _CANDIDATE_STAGING_PHASES):
        return False
    batch = (state.get('diagnostics') or {}).get('batch') or {}
    feature_results = state.get('featureResults')
    if (failure.get('featureSelection')
            or (isinstance(batch, dict) and batch.get('featureSelection'))
            or (isinstance(feature_results, dict) and any(
                isinstance(row, dict)
                and (row.get('phase') in {'error', 'interrupted', 'staging'} or row.get('status') == 'error')
                for row in feature_results.values()
            ))):
        return False
    app = state.get('application') or {}
    running_rev = _hex40(app.get('runningRevision'))
    failed_rev = _hex40(failure.get('revision'))
    running_ver = _version_tuple(app.get('current'))
    failed_ver = _version_tuple(failure.get('expectedVersion'))
    if failed_ver is None and failed_rev and _hex40(app.get('revision')) == failed_rev:
        failed_ver = _version_tuple(app.get('latest'))
    # Version ordering takes precedence over revision equality: never supersede
    # a failure targeting a known newer application version.
    if running_ver and failed_ver and running_ver < failed_ver:
        return False
    # Positive proof: running host version strictly exceeds the failed target version.
    if running_ver and failed_ver and failed_ver < running_ver:
        return True
    # Positive proof: running host already matches the failed candidate revision
    # and no update for that target is still actively offered (including
    # packaged/composed runtime-bytes updates on the same revision).
    if (running_rev and failed_rev and running_rev == failed_rev
            and app.get('status') != 'update'
            and not state.get('appAvailable')
            and not (app.get('releaseRecipe') and app.get('status') != 'current')):
        return True
    return False

PREPARED_WAITING = 'Application release validated. Waiting for work to finish before restarting.'
PREPARED_STARTING = 'Application release validated. No work is running. Amplifier installs the update and restarts by itself.'
STALE_STAGE_KEYS = ('Amplifier did not switch component versions. The version that it would switch to may still hold '
                    'an old copy of the keys file, and Amplifier could not replace or remove that copy. Amplifier '
                    'did not check that version with the old copy. Current components remain active.')

# Attempt IDs of the app replacements that THIS process executes at this moment.
# Never saved. `updates.activation` in saved or restored state is a copy for
# readers. It is never the evidence that hides a replacement marker.
_EXECUTING = set()


def maintenance_view(service):
    """Observed installation state for the local launcher; no check or inventory scan.

    Reuse the update owner's current projection. In particular, old diagnostic
    failures do not become current problems just because a terminal reads them.
    The application and its bundled page have one version. Native viewers report
    their own version; this host cannot claim that a remote viewer is current.
    """
    import copy
    state = service.state.get('updates', {})
    application = state.get('application', {})
    parts = [{'id': 'application', 'name': 'Amplifier service and web interface',
              'version': application.get('current'),
              'revision': application.get('runningRevision')}]
    native = application.get('native')
    if isinstance(native, dict):
        parts.append({key: native[key] for key in
                      ('id', 'name', 'current', 'latest', 'source', 'status', 'updateAvailable', 'detail')
                      if key in native})
    parts.extend({key: row[key] for key in ('id', 'name', 'kind', 'current') if key in row}
                 for row in state.get('items', []) if row.get('id') != 'application')
    return copy.deepcopy({
        'channel': service.state.get('settings', {}).get('updates', {}).get('channel', 'recommended'),
        'updates': {**{key: state[key] for key in ('phase', 'detail', 'currentStatus', 'lastCheck',
            'applicationIntent', 'applicationResult', 'activation') if key in state},
            'canInstall': bool((state.get('available') or state.get('pendingApp')
                or (native or {}).get('updateAvailable') or (state.get('currentStatus') or {}).get('action') == 'install')
                and state.get('phase') not in {'checking', 'staging', 'validating', 'activating'}
                and not state.get('pendingRestart') and state.get('pendingReplacement') is None)},
        **({'nativeUpdate': {key: state['nativeUpdate'][key] for key in
            ('requestId', 'operation', 'status', 'readyToExit', 'requestSha256', 'channel', 'message')
            if key in state['nativeUpdate']}} if isinstance(state.get('nativeUpdate'), dict) else {}),
        'parts': parts,
    })


def claim_replacement(attempt):
    _EXECUTING.add(attempt)


def release_replacement(attempt):
    """Synchronous and total. The owner calls it before any wait when it ends."""
    _EXECUTING.discard(attempt)


def _replacing(state):
    """A replacement that this process executes now, in a state that still says so."""
    marker = state.get('pendingReplacement')
    return bool(isinstance(marker, dict) and isinstance(marker.get('attemptId'), str)
                and marker['attemptId'] in _EXECUTING
                and state.get('phase') == 'activating' and not state.get('error')
                and not state.get('pendingRestart'))


def _prepared(state):
    """The saved state of a validated app that nothing has started to install."""
    return bool(state.get('pendingApp') and state.get('phase') == 'app-staged'
                and not state.get('error') and not state.get('pendingRestart')
                and state.get('pendingReplacement') is None
                and (state.get('application') or {}).get('canInstall') is not False)


def _starting(state):
    """A prepared app that the owner's next pass activates by itself."""
    if not _prepared(state) or state.get('blockers'):
        return False
    from .safe_update import cancelled_for_candidate
    if cancelled_for_candidate(state.get('pendingApp')):
        return False
    from .update_readiness import valid_update_intent
    from .updates import UpdateManager
    # Match the saved holds before tick/app reach activation. Operation locks
    # themselves are not a hold: staging publishes while it owns that lock.
    # A prepared state excludes every branch of awaiting_restart(): it has no
    # marker, no pending restart and no error phase.
    if (not valid_update_intent(state.get('applicationIntent'))
            or (state.get('pendingSmartTools') and not UpdateManager.independent_tool_results(state)
                and (state.get('applicationIntent') or {}).get('scope') != 'app')):
        return False
    drain = state.get('drain') or {}
    return not (drain.get('phase') in {'draining', 'replacing', 'releasing'}
                or drain.get('phase') == 'waiting' and any(
                    not row.get('ready') and not row.get('suppressed')
                    for row in drain.get('workers', {}).values()))


def activation(manager):
    """Derive live app progress from resident state, never from saved ownership."""
    state = manager.service.state['updates']
    if _replacing(state):
        return 'installing'
    if not _prepared(state):
        return None
    if state.get('blockers'):
        return 'waiting'
    # A closed manager and an unreadable handoff commit are facts of this
    # process. The saved state does not hold them.
    if (getattr(manager, 'closed', False) or getattr(manager, '_manual_handoff_commit_unknown', False)
            or not _starting(state)):
        return None
    return 'starting'


def browser_view(updates):
    """Project current controls without rewriting the operation's state.

    The bundled client reads currentStatus and activation directly. In-progress
    replacement markers remain visible as facts, without masquerading as failure.
    A saved activation claim has no authority after its resident owner ends.
    """
    claim = updates.get('activation')
    live = bool(claim == 'installing' and _replacing(updates)
                or claim == 'starting' and _starting(updates))
    if claim in {'starting', 'installing'} and not live:
        updates = {**updates, 'activation': None}
    drain = updates.get('drain') or {}
    if drain.get('safeUpdate') and drain.get('phase') != 'released':
        from .safe_update import adoption_target
        expected = adoption_target(drain)
        result = updates.get('applicationResult') or {}
        updates = {**updates, 'forceRestartTarget': None, 'safeResumeTarget': None, 'safeUpdateStatus': {
            'phase': drain['phase'], 'queued': len(drain['messages']),
            'waiting': len({r['sessionId'] for r in updates.get('blockers', []) if r.get('sessionId')}),
            'appReady': result.get('phase') == 'restart-ack' and all(result.get(k) == expected.get(k) for k in ('attemptId', 'revision'))}}
    if not live and (updates.get('forceRestartTarget') is None or sys.platform != 'win32'):
        return updates
    view = {**updates, 'forceRestartTarget': None}
    if live:
        if view.get('safeResumeTarget'):
            view['safeResumeTarget'] = None
    return view


def configuration(manager):
    from .host.config import read_config
    from .runtime_profiles import configuration_key
    config = read_config(manager.home, home=manager.home, global_only=True)
    return configuration_key(config.settings, manager.home), config


def read_connection(manager):
    """Read whether a component update must wait for an AI connection.

    Unreadable settings make no claim: the update's own preparation reports them.
    """
    from .profile_catalog import connection as selected
    try:
        return selected(configuration(manager)[1])
    except Exception:  # Includes the settings parser's own error type.
        return {}


def active_evidence(manager, *, explain_configuration=False, allow_additions=False):
    """Verify the selected graph, never prepare it or admit changed declarations.

    Preparation requires the default, configuration-matching proof. The health
    owner can also explain a verified older installation whose current settings
    no longer match, without resurrecting failures predating its activation.

    `allow_additions` is about a package that the generation's record does not
    name. The default compares exactly, and a preparation asks that way
    (update_partial.Preparation.verify_baseline): one package more ends its
    proof. Only the health read (refresh) asks with True, as a
    conversation-worker start does (runtime_qualification.active_install_overrides).
    A connection check can install one more package into this environment, and
    that is not a failed update. A recorded package that is missing or changed
    ends the proof with either value. The proof names the recorded packages
    only, never an added one.
    """
    from .updates import active_release
    from .runtime_environment import project_path
    from .runtime_qualification import verify_recorded
    from .runtime_profiles import configuration_key
    try:
        pointer = active_release(manager.home)
        generation = pointer.get('current')
        if not isinstance(generation, str) or not re.fullmatch('[a-f0-9]{32}', generation):
            return {}
        stage = manager.directory / 'releases' / generation
        marker = json.loads((stage / 'validated.json').read_text())
        profiles = json.loads((stage / 'profiles-qualified.json').read_text())
        graph = json.loads((stage / 'runtime-installed.json').read_text())
        plan = json.loads((stage / 'plan.json').read_text())
        batches = manager.diagnostics.state.get('completedBatches', [])
        activation = next((b for b in reversed(batches)
            if b.get('revision') == generation and b.get('phase') == 'ecosystem-activation'), None)
        if activation is None:
            # Older bounded summaries stored the revision only in the exact
            # terminal event. This is receipt identity, not incident matching.
            for batch in reversed(batches):
                event = next((row for row in manager.diagnostics.state.get('events', [])
                    if row.get('revision') == generation and row.get('phase') == 'ecosystem-activation'
                    and row.get('status') == 'succeeded' and row.get('attemptId') == batch.get('attemptId')
                    and row.get('at') == batch.get('completedAt')), None)
                if event:
                    activation = {**batch, 'revision': generation}
                    break
        if (plan.get('mode') not in {'worker', 'data'}
                or marker.get('generationSchema') != 1 or marker.get('workerProtocol') != 1
                or not graph or any(not isinstance(row, dict) or not row.get('name') for row in graph)
                or not profiles.get('profiles')
                or not isinstance(profiles.get('configuration'), str)
                or not re.fullmatch('[a-f0-9]{64}', profiles['configuration'])
                or not 0 < marker['createdAt'] <= pointer['at']
                or activation and not 0 < activation['startedAt'] <= marker['createdAt'] <= pointer['at'] <= activation['completedAt']):
            return {}
        _, config = configuration(manager)
        observed_configuration = configuration_key(config.settings, manager.home, stage)
        configuration_changed = profiles.get('configuration') != observed_configuration
        if configuration_changed and not explain_configuration:
            return {}
        project = project_path(manager.home, generation)
        if (project / 'uv.lock').read_bytes() != (stage / 'runtime.lock').read_bytes():
            return {}
        # Compare with the record that was read and validated above: a record
        # that disappears after that read must not skip the comparison.
        verify_recorded(project, stage, expected=graph, allow_additions=allow_additions)
        terminal = None
        if activation is None:
            # App updates can age the selected activation out of eight summaries.
            # Its original terminal event proves completion, not batch start/scope.
            terminal = manager.diagnostics.retained_activation(generation,
                selected_at=pointer['at'], qualified_at=marker['createdAt'])
        # An observation that raced a new pointer/configuration is not evidence
        # for whichever installation won that race.
        if active_release(manager.home) != pointer:
            return {}
        _, current_config = configuration(manager)
        if observed_configuration != configuration_key(current_config.settings, manager.home, stage):
            return {}
        limitation = {'configurationChanged': True} if configuration_changed else {}
        from urllib.parse import urlsplit
        components = {row['name'] for row in graph}
        for row in graph:
            source = (row.get('cacheSource') or {}).get('url') or (row.get('directUrl') or {}).get('url')
            if isinstance(source, str):
                components.add(urlsplit(source).path.rstrip('/').rsplit('/', 1)[-1].removesuffix('.git'))
        if activation is None and terminal is None:
            # The durable pointer precedes runtime promotion. It proves which
            # graph is selected, not that promotion completed. Losing bounded
            # history therefore yields a neutral limitation, never healthy proof.
            return {'generation': generation, 'activationUnknown': True,
                    'qualifiedAt': marker['createdAt'], 'configuration': profiles['configuration'],
                    'packages': {row['name'] for row in graph}, 'components': components, **limitation}
        if activation is None:
            return {'generation': generation, 'verifiedAt': terminal['at'],
                    'qualifiedAt': marker['createdAt'],
                    'configuration': profiles['configuration'], 'attemptId': terminal['attemptId'],
                    'activationReceipt': terminal, 'activationSelection': pointer,
                    'packages': {row['name'] for row in graph}, 'components': components, **limitation}
        return {'generation': generation, 'verifiedAt': activation['completedAt'],
                'startedAt': activation['startedAt'],
                'qualifiedAt': marker['createdAt'],
                'configuration': profiles['configuration'], 'attemptId': activation['attemptId'],
                'packages': {row['name'] for row in graph}, 'components': components, **limitation}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}  # Unknown evidence is not a healthy installed graph.


def _never_selected(pointer):
    """True while the pointer has never named a component generation."""
    return not pointer.get('current') and not pointer.get('previous')


def packaged_evidence(manager):
    """Observe the serving base, not extension or existing-worker readiness.

    None means the legacy generation/setup owners apply. An invalid claimed
    payload gives no proof and must not borrow an older generation's health.
    Full payload verification is cached by the serving owner; this read occurs
    at refresh, never on each status publication.
    """
    from .consumer_updates import running_runtime
    from .consumer_runtime import channel_selected
    try:
        runtime = running_runtime(manager.home)
        if runtime is None or not channel_selected(runtime):
            return None
        return {'packagedRuntime': {
            'bundleSha256': runtime.sha256,
            'packageCount': len(runtime.manifest['build_inputs']['wheels'])}}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def setup_evidence(manager):
    """Verify setup's own record on an installation that never selected a generation.

    Setup installs the declared worker dependencies and records them. No
    generation is selected until the first component update, so the generation
    proof above is always empty there, and no check can produce it.

    A packaged installation uses the serving payload's verified inventory, not
    the legacy dependency receipts. Otherwise this applies the checks of a
    conversation-worker start to that record: lock,
    manifest, recorded packages and installer policy. Packages are compared by
    name, version and source, and a local checkout also by its tracked content;
    the files of an installed wheel are not read, and packages that were added
    after setup are not compared with anything.
    It is not a qualification and preparation never consults it. A later
    completed desired-state check can establish that older failed preparation
    is no longer needed; the recorded attempt remains failed.
    """
    import subprocess
    from .installation_runtime import status
    from .runtime_environment import receipt_directory
    from .updates import active_release
    try:
        pointer = active_release(manager.home)
        if not _never_selected(pointer):
            # A selected generation is verified by its own receipts only. An
            # installation that went back from a generation keeps its report.
            return {}
        observed = status(manager.home)
        if (observed.get('ok') is not True or observed.get('prepared') is not True
                or observed.get('generation') is not None
                or type(observed.get('packageCount')) is not int or observed['packageCount'] < 1):
            return {}
        if observed.get('packaged') is True:
            # The canonical status owner verified this serving complete payload.
            # Reuse that one inventory read; do not manufacture a legacy record.
            digest = observed.get('bundleSha256')
            if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
                return {}
        elif observed.get('packaged') is not False:
            record = receipt_directory(manager.home) / 'runtime-installed.json'
            # Bind to the exact record status compared, still present unchanged.
            if observed.get('recordSha256') != hashlib.sha256(record.read_bytes()).hexdigest():
                return {}
        if active_release(manager.home) != pointer:
            return {}
        return {'setupRecord': True, 'packageCount': observed['packageCount']}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return {}  # Unknown evidence is not a healthy installed graph.


def cached_evidence(manager):
    """The proof of the last refresh, as far as it still applies.

    Setup's record is a proof only while the pointer has never named a
    generation. An activation writes the pointer, then promotes the workers,
    and publishes and refreshes only after that; a failed promotion publishes
    no selection at all. So the published copy is not enough: a held setup
    proof is checked against the pointer itself, one small file read for each
    use. The proof of a generation is returned as it is.
    """
    evidence = getattr(manager, '_active_update_evidence', None) or {}
    if not evidence.get('setupRecord'):
        return evidence
    if manager.service.state['updates'].get('release'):
        return {}
    from .updates import active_release
    try:
        return evidence if _never_selected(active_release(manager.home)) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}  # An unreadable pointer is not "no generation".


def preparation_key(manager, rows):
    """Private witness for expensive work, not permission to install or a URL log."""
    from .updates import active_release
    from . import __version__
    source_key, config = configuration(manager)
    keys = ('id', 'kind', 'url', 'ref', 'current', 'latest', 'subdirectory', 'package',
            'status', 'eligible', 'policyOrigin', 'updateTier')
    selected = []
    for row in rows:
        value = {key: row[key] for key in keys if key in row}
        if (row.get('status') == 'check_failed' and row.get('availabilityFailure') is True
                and row.get('sourceUpdate') in {'failed', 'dependency-held'}
                and isinstance(row.get('latest'), str) and re.fullmatch('[a-f0-9]{40}', row['latest'])
                and row.get('current') != row['latest']):
            # A receipt-derived retained presentation is the same desired graph
            # as its pre-suppression update row, not a new qualification input.
            # Unknown fresh failures never receive this classification.
            value['status'] = 'update'
        selected.append(value)
    selected.sort(key=lambda row: json.dumps(row, sort_keys=True))
    # The dependency graph key deliberately omits module values/identities.
    # Qualification consumes them through host.session._apply_settings; fixing
    # those values (or disabling a failing module) must permit a new attempt.
    # Hash only runtime configuration and the canonical offered-profile set,
    # not unrelated preferences or the publication counter. Values stay private.
    from .bundles import profile_candidates
    qualification = {key: config.settings.get(key) for key in
        ('config', 'modules', 'overrides', 'configurator', 'routing', 'decision_models')}
    data = [__version__, active_release(manager.home).get('current'), source_key,
            qualification, config.active_bundle, profile_candidates(config), selected]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def retain_environment_failure(error, stage, attempt):
    """Private candidate evidence from the actual canonical expansion failure."""
    from pathlib import Path
    from .host.config import MissingConfiguredEnvironment, write_private
    if not isinstance(error, MissingConfiguredEnvironment):
        return
    stage = Path(stage)
    if not re.fullmatch('[a-f0-9]{32}', stage.name) or not re.fullmatch('[a-f0-9]{32}', attempt or ''):
        return
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,255}', error.reference):
        return
    write_private(stage / 'missing-environment.json', json.dumps({
        'candidate': stage.name, 'attemptId': attempt, 'reference': error.reference}),
        owned_root=stage)


def environment_repaired(manager, batch):
    """Only the bound missing-environment failure can use this availability fact."""
    import os
    import stat
    from .host.config import missing_environment_available
    failure = batch.get('failure') or manager.diagnostics.state.get('lastFailure') or {}
    if ((batch.get('retry') or {}).get('mode') != 'changed-inputs'
            or failure.get('attemptId') != batch.get('attemptId')
            or (failure.get('reason') or failure.get('probe', {}).get('reason')) != 'missing-configured-environment'):
        return False
    proof = batch.get('preparation') or {}
    candidate = proof.get('candidate')
    if not isinstance(candidate, str) or not re.fullmatch('[a-f0-9]{32}', candidate):
        return False
    stage = manager.directory / 'releases' / candidate
    try:
        from .staged_sources import owned_path
        path = owned_path(stage / 'missing-environment.json', manager.directory / 'releases')
        if [stage.stat().st_dev, stage.stat().st_ino] != proof.get('directoryIdentity'):
            return False
        if pointer_witness(manager) != proof.get('activeBefore'):
            return False
        if os.name == 'nt':
            from .windows_files import directory
            with directory(stage, owned_root=manager.directory / 'releases') as pinned:
                raw = pinned.read_private(path.name, limit=2048)
        else:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, 'rb') as source:
                info = os.fstat(source.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    return False
                raw = source.read(2049)
                if len(raw) > 2048:
                    return False
        evidence = json.loads(raw)
        if (not isinstance(evidence, dict) or set(evidence) != {'candidate', 'attemptId', 'reference'}
                or evidence['candidate'] != candidate or evidence['attemptId'] != batch.get('attemptId')):
            return False
        return missing_environment_available(evidence['reference'])
    except (OSError, ValueError, TypeError, KeyError):
        return False  # Absent/expired/malformed evidence never grants retry.


def retry_decision(batch, key):
    retry = batch.get('retry') or {}
    if retry.get('mode') == 'fresh-intent':
        return None  # The old candidate was retired, not retried.
    if retry.get('mode') == 'inspect':
        return 'inspect'  # Changed inputs cannot prove an uncertain effect absent.
    if retry.get('inputKey') != key:
        return None
    # Saved legacy deadlines/counters are not evidence of a changed input.
    # The same failure owner admits a deliberate Install; Check and ticks do not.
    return 'changed-inputs' if retry else None


def record_retry(batch, key, failure):
    batch['retry'] = {'inputKey': key, 'mode':
                      'inspect' if failure.get('status') == 'interrupted' else 'changed-inputs'}


def pointer_witness(manager):
    """Exact durable pointer bytes, including absence; no moving-ref inference."""
    from .updates import active_release
    active_release(manager.home)  # Reject malformed identities, not just hash them.
    path = manager.directory / 'active.json'
    if path.is_symlink():
        raise ValueError('The component pointer is not an owned file.')
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def pending_preparation(diagnostics):
    """One unresolved component operation, independent of the display batch."""
    batch = diagnostics.get('componentPreparation', diagnostics.get('batch', {}))
    return batch if (batch.get('retry') or {}).get('mode') == 'inspect' else None


def retain_preparation(diagnostics):
    """Preserve exact existing proof before another domain replaces its batch."""
    import copy
    if (diagnostics.get('componentPreparation', {}).get('retry') or {}).get('mode') == 'inspect':
        return
    batch = diagnostics.get('batch', {})
    if batch.get('kind') != 'ecosystem' or not batch.get('retry'):
        return
    terminal = next((row for row in reversed(diagnostics.get('events', []))
        if row.get('attemptId') == batch.get('attemptId') and
        row.get('phase') == 'ecosystem-stage' and row.get('status') in {'failed','interrupted'}), None)
    diagnostics['componentPreparation'] = copy.deepcopy({
        'attemptId': batch.get('attemptId'), 'kind': batch.get('kind'),
        'revision': diagnostics.get('revision'), 'retry': batch.get('retry'),
        'preparation': batch.get('preparation'), 'terminal': terminal,
        'failure': diagnostics.get('lastFailure') if
            diagnostics.get('lastFailure', {}).get('attemptId') == batch.get('attemptId') else None})


async def candidate_copy(proof, operation, *args):
    """Cancellation must not pretend a to_thread copy has stopped.

    Only the initial, candidate-only snapshot copies use this helper. If the
    owned thread does not settle promptly, retain the inspection fence instead.
    No subsequent fetch, installer or native initialization is started here.
    """
    import asyncio
    proof['copySettled'] = False
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.wait_for(asyncio.shield(task), 5)
        except (Exception, asyncio.CancelledError):
            pass
        raise
    finally:
        proof['copySettled'] = task.done() and not task.cancelled()


def preparation_owner_stopped(manager, proof):
    """Require a different host run AND passive proof its process has exited.

    A different instance ID alone is not process-exit evidence (another host
    may exist). Missing/legacy ownership, PID reuse and liveness uncertainty
    retain the fence. Never signal a Windows process to test its liveness.
    """
    from .generation_leases import _process_exists
    host = getattr(manager.service, 'instance_id', None)
    owner, pid = proof.get('host'), proof.get('hostPid')
    if (not isinstance(host, str) or not host or not isinstance(owner, str)
            or not owner or owner == host or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF):
        return False
    try:
        return not _process_exists(pid)
    except (OSError, OverflowError, ValueError):
        return False


def reconcile_preparation(manager):
    """Retire inert preparation, never resume it or establish update success.

    Called under the update lock. A settled snapshot can be retired by explicit
    intent in its own host; later preparation requires a successor host. Neither
    path permits a validated candidate or activation effects.
    """
    diagnostics = manager.diagnostics.state
    batch = diagnostics.get('componentPreparation') or {}
    proof = batch.get('preparation') or {}
    state = manager.service.state['updates']
    candidate = proof.get('candidate')
    stopped = preparation_owner_stopped(manager, proof)
    settled_copy = proof.get('boundary') == 'copy-only' and proof.get('copySettled') is True
    if (diagnostics.get('storageUnavailable') or batch.get('kind') != 'ecosystem'
            or not batch.get('attemptId')
            or not isinstance(candidate, str) or not re.fullmatch('[a-f0-9]{32}', candidate)
            or batch.get('revision') != candidate
            or not (settled_copy or stopped and proof.get('boundary') in {'copy-only', 'preparing'})
            or not proof.get('interruptedAt') or 'activeBefore' not in proof
            or any(state.get(key) for key in ('pendingApp', 'pendingRelease',
                                              'pendingRestart', 'pendingReplacement', 'pendingSmartTools'))
            or state.get('phase') == 'activating'):
        return False
    try:
        from .updates import active_release
        stage = manager.directory / 'releases' / candidate
        if (stage.is_symlink() or stage.resolve() != manager.directory.resolve() / 'releases' / candidate
                or [stage.stat().st_dev, stage.stat().st_ino] != proof.get('directoryIdentity')
                or any((stage / name).exists() or (stage / name).is_symlink()
                       for name in (('validated.json',) if stopped else ('plan.json', 'validated.json')))
                or candidate in (active_release(manager.home).get('current'), active_release(manager.home).get('previous'))
                or pointer_witness(manager) != proof['activeBefore']):
            return False
        latest = batch.get('terminal') or {}
        if (latest.get('attemptId') != batch['attemptId'] or latest.get('status') != 'interrupted'
                or latest.get('phase') != 'ecosystem-stage'):
            return False
        if any(row.get('attemptId') == batch['attemptId'] and
               row.get('phase') in {'ecosystem-activation', 'ecosystem-rollback'}
               for row in diagnostics.get('events', [])):
            return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    manager.diagnostics.record('ecosystem-preparation-reconciled', 'succeeded')
    if diagnostics.get('storageUnavailable'):
        return False
    diagnostics.pop('componentPreparation', None)
    if diagnostics.get('batch', {}).get('attemptId') == batch['attemptId']:
        diagnostics['batch']['retry'] = {**batch['retry'], 'mode': 'fresh-intent', 'reconciledAt': time.time()}
    return True


def current(state, evidence=None, *, explicit_retry=False, connection=None, retry_failure=None):
    """Pure projection of operation/desired/active state; no IO and no read flags.

    One fact is not in the state: whether this process executes the app
    replacement that a marker names (_EXECUTING). Without it the marker reads
    as an unconfirmed outcome.
    """
    evidence = evidence or {}
    connection = connection or {}
    seq = state.get('sequence') or {}
    app = state.get('application') or {}
    diagnostics = state.get('diagnostics') or {}
    batch = diagnostics.get('batch') or {}
    phase = state.get('phase')
    desired_current = seq.get('stage') == 'complete' and app.get('status') == 'current'
    updates_available = (state.get('available') or any(
        (seq.get(tier) or {}).get('available') for tier in ('included', 'other')))
    def result(status, title, detail, *, action=None, component=None, failure=None):
        retry_check = state.get('retryCheck') or {}
        if (status in {'action-required', 'protected'} and failure
                and retry_check.get('result') == 'retried' and retry_check.get('attemptId')
                and retry_check['attemptId'] == failure.get('attemptId')):
            detail += ' Amplifier checked the sources again before this attempt.'
        if status == 'current' and retry_check.get('result') == 'nothing-to-install':
            detail += ' Amplifier checked the sources again. Nothing is left to install.'
        if (failure and failure.get('kind') == 'ecosystem' and connection.get('needed')
                and (failure.get('reason') or (failure.get('probe') or {}).get('reason')) != 'ai-connection-needed'):
            # A record of this exact refusal carries the same guidance already.
            detail += ' No AI connection is set up yet. A component update starts only after you set one up in Settings.'
        value = {'status': status, 'title': title, 'detail': detail,
                'actionRequired': status in {'action-required', 'protected', 'unverified'},
                'action': action, 'component': component}
        limitation = {key: True for key in ('activationUnknown', 'configurationChanged')
                      if evidence.get(key) is True}
        if limitation:
            value['proofLimitation'] = limitation
        if failure:
            # Reuse the support-report allowlist; no exception text, source URLs
            # or private paths become current-health metadata.
            from .update_report import event
            selected = event(failure)
            value['selectedFailure'] = selected
            for source, target in (('kind', 'failureKind'), ('attemptId', 'failureAttemptId'),
                                   ('phase', 'failurePhase'), ('at', 'failureAt')):
                if source in selected:
                    value[target] = selected[source]
        return value
    def failed(failure):
        reason = failure.get('reason') or failure.get('probe', {}).get('reason')
        component = failure.get('package') or failure.get('probe', {}).get('package') or failure.get('component')
        if reason in DETERMINISTIC:
            return result('protected', 'Component source needs review',
                          failure_guidance(failure) or 'A source or configuration conflict prevented this update. Current components remain active. Review source settings or share diagnostics; unchanged automatic attempts are paused.',
                          action='sources', component=component, failure=failure)
        return result('action-required', 'Update could not finish',
                      state.get('error') or failure_guidance(failure) or 'The update did not finish. Your current installation is kept. Check for updates to try again.',
                      action='diagnostics', component=component, failure=failure)
    if state.get('activation') == 'installing' and _replacing(state):
        return result('working', 'Updating Amplifier',
                      state.get('detail') or 'Installing the app update and restarting…')
    if state.get('pendingReplacement') is not None:
        return result('unverified', 'Installation needs verification',
                      'The application replacement outcome is not confirmed. Work remains protected; inspect the update diagnostics before another installation.', action='diagnostics')
    if state.get('pendingRestart'):
        pending_restart = state['pendingRestart']
        attempt_id = pending_restart.get('attemptId') if isinstance(pending_restart, dict) else None
        events = diagnostics.get('events') if isinstance(diagnostics, dict) else None
        latest_readiness = next(
            (row for row in reversed(events if isinstance(events, list) else [])
             if isinstance(row, dict)
             and row.get('phase') == 'restart-readiness'
             and attempt_id
             and row.get('attemptId') == attempt_id),
            None,
        )
        failed = (phase in {'error', 'interrupted'}
                  or (isinstance(pending_restart, dict) and pending_restart.get('requestStatus') == 'rejected')
                  or bool(state.get('error'))
                  or (isinstance(latest_readiness, dict)
                      and latest_readiness.get('status') in {'failed', 'interrupted'}))
        return result('action-required' if failed else 'waiting',
                      'Restart needs attention' if failed else 'Waiting for restart confirmation',
                      state.get('error') if failed and state.get('error')
                      else 'A healthy restarted application must confirm this exact update. No installation is replayed.',
                      action='diagnostics' if failed else None)
    if phase in {'checking', 'staging', 'validating', 'activating'}:
        return result('working', 'Checking for updates' if phase == 'checking' else 'Updating Amplifier',
                      state.get('detail') or 'Preparing and checking the requested update.')
    if state.get('error') == STALE_STAGE_KEYS:
        # A refused activation changed nothing. Its current explanation takes
        # precedence over earlier failure records.
        return result('action-required', 'Update needs attention', STALE_STAGE_KEYS, action='diagnostics')
    if state.get('pendingApp') or state.get('pendingRelease'):
        if any(row.get('kind') == 'checkout-handoff' or row.get('reasonCode') in {
                'management-tasks-unavailable', 'management-lock-unavailable', 'runtime-observer-unavailable'}
                for row in state.get('blockers', [])):
            return result('action-required', 'Update needs attention',
                          'Automatic restart is paused because Amplifier cannot confirm earlier work has finished. The current app is kept.',
                          action='diagnostics')
        if state.get('activation') == 'starting' and _starting(state):
            return result('working', 'Updating Amplifier', PREPARED_STARTING)
        if (state.get('pendingRelease') and not state.get('pendingApp')
                and not state.get('error') and phase not in {'error', 'interrupted'}
                and (state.get('plan') or {}).get('activation') == 'per-worker'
                and all(row.get('runnerSource') or row.get('failure')
                        for row in state.get('pendingSmartTools', []))):
            return result('working', 'Finishing your update',
                          'You can keep working while Amplifier finishes the update.')
        if phase == 'interrupted' and state.get('pendingApp') and not state.get('error'):
            return result('action-required', 'Update was interrupted',
                          'The previous update download was interrupted. Choose Update Amplifier to try again.',
                          action='install')
        from .safe_update import cancelled_for_candidate, idle_wait
        if cancelled_for_candidate(state.get('pendingApp')) and not state.get('error'):
            return result('available', 'Update ready to install',
                          'The update is downloaded and ready whenever you choose to restart Amplifier.')
        return result('action-required' if state.get('error') else 'waiting',
                      'Update needs attention' if state.get('error') else 'Update ready; waiting for work',
                      state.get('error') or (
                          'Current work can finish; new work is paused until Amplifier restarts.'
                          if idle_wait(state) else
                          'Amplifier will finish updating when current work is finished.'),
                      action='diagnostics' if state.get('error') else None)
    if pending_preparation(diagnostics):
        return result('action-required', 'Component preparation was interrupted',
                      'Component updates are paused. Restart Amplifier, then check for updates. A new host can retire an inactive candidate only when its recorded owner has stopped; unknown ownership or other uncertain outcomes need diagnostic review.',
                      action='diagnostics')
    outcomes = state.get('componentResults') or []
    retained = [row for row in outcomes if row.get('status') in {'failed', 'dependency-held'}]
    if retained and not state.get('available'):
        updated = sum(row.get('status') == 'updated' for row in outcomes)
        return result('action-required', 'Some components kept their working versions',
                      f'{updated} source records updated; {len(retained)} retained after a source failure or dependency hold. ' +
                      ('New work uses the qualified combination. Install explicitly to retry; prior failures remain in history.'
                       if explicit_retry else
                       'New work uses the qualified combination. Check source availability before retrying; prior failures remain in history.'),
                      action='install' if explicit_retry else 'sources')
    local_changes = [r for r in state.get('items', []) if r.get('status') == 'local_changes']
    issues = [r for r in state.get('items', []) if r.get('status') == 'check_failed'
              and r.get('id') != 'application' and r.get('kind') != 'app']
    if issues:
        row = issues[0]
        return result('action-required', 'A source could not be checked',
                      row.get('detail') or 'The installed source is preserved. Review its source details before updating.',
                      action='sources', component=row.get('label'))
    if any((seq.get(tier) or {}).get('issues', 0) > sum(
            row.get('updateTier') == tier for row in local_changes) for tier in ('included', 'other')):
        return result('action-required', 'Some sources need review',
                      'A component check is incomplete or a local change is protected. Review source details before updating.',
                      action='sources')
    # An old failed candidate is not an incident against the installed app.
    # Only the operation's present failure state selects a diagnostic here;
    # availability, installed proof and pending effects have independent owners.
    if state.get('error') or phase in {'error', 'interrupted'}:
        failure = diagnostics.get('lastFailure') or {}
        attempt = batch.get('attemptId') or diagnostics.get('attemptId')
        check_started = state.get('lastAttempt')
        if (attempt and failure.get('attemptId') != attempt
                or type(check_started) in (int, float) and (
                    type(failure.get('at')) not in (int, float) or failure['at'] < check_started)):
            failure = {}  # Another operation/check must not borrow the old cause.
        if not superseded_application_failure(state, failure, evidence=evidence):
            return failed(failure)
    if any(row.get('failure') for row in state.get('pendingSmartTools', [])):
        return result('action-required', 'Some tools were not updated',
                      'Their current versions remain installed. Review the failed tool to retry or keep its current version.',
                      action='tools')
    if (connection.get('needed') and not state.get('appAvailable') and not seq.get('nextStage')
            and any(row.get('status') == 'update' and row.get('kind') not in {'app', 'smart tool'}
                    and row.get('id') != 'application' for row in state.get('items', []))):
        # Not a failure and not an attempt: a component update qualifies the
        # selected conversation profile, which has no provider yet. Application
        # and Smart Tool updates do not wait.
        return result('waiting', 'Components update after you set up an AI connection',
                      'The application release could not be checked. The component update waits for another reason. Amplifier checks new components together with an AI connection, and none is set up yet. Set up an AI connection in Settings. The component update can then start.'
                      if app.get('status') == 'check_failed' else
                      'Nothing failed. Amplifier checks new components together with an AI connection, and none is set up yet. Set up an AI connection in Settings. The update can then start.',
                      action='connect')
    if (retry_failure and not state.get('appAvailable') and not seq.get('nextStage')
            and any(row.get('status') == 'update'
                    and row.get('kind') not in {'app', 'smart tool'}
                    and row.get('id') != 'application' for row in state.get('items', []))
            and not any(row.get('status') == 'update' and row.get('kind') == 'smart tool'
                        for row in state.get('items', []))):
        # The checked inputs still meet the preparation owner's retry hold.
        # Independent app/tool work and current connection guidance take priority.
        return failed(retry_failure)
    if seq.get('nextStage'):
        # This is continuation of the accepted request, not another offer to
        # install. The same projection must describe the busy controls.
        return result('working', 'Finishing your update',
                      'Amplifier is finishing the remaining update steps. This continues automatically.')
    if updates_available:
        return result('available', 'Updates available',
                      'Eligible component updates can continue independently. The application release check still needs attention.'
                      if app.get('status') in {'check_failed', 'release_channel_needed'} else
                      'The app and eligible components can update while preserving configured pins and local sources.', action='install')
    if app.get('status') in {'check_failed', 'release_channel_needed'}:
        return result('action-required', 'Application check needs attention',
                      app.get('detail') or 'The application release could not be checked. Component results remain separate; check for updates again.',
                      action='check', component='Amplifier')
    if local_changes or desired_current:
        if evidence.get('configurationChanged'):
            if evidence.get('packagedRuntime'):
                return result('unchecked', 'Application is up to date',
                              'The packaged components match this application. Custom component status needs a new check for your current settings.',
                              action='check')
            # Nothing failed, and nothing is required of the person: a saved AI
            # connection gives this state. A quiet status, so no unread mark.
            # Known here: the key of the settings is not the key of the record,
            # and each recorded package is installed as recorded (the health
            # read accepts a package more: active_evidence, allow_additions).
            # Not known: that the person changed a setting. A new app version
            # can compute another key for the same settings. The text holds
            # with automatic checks on and off, and it promises no result of
            # the next check.
            return result('unchecked', 'The components need a new check for your current settings',
                          'The components that Amplifier recorded are installed as recorded. Amplifier has no record that it checked them with your current AI connections and other settings. A new AI connection is one cause. The next update check looks for the components that your current settings need. To check now, select Check for updates.',
                          action='check')
        if evidence.get('activationUnknown'):
            return result('unchecked', 'Application is up to date' if app.get('status') == 'current' else 'Current components kept',
                          'The installed graph matches its recorded qualification. Its older activation receipt is no longer retained, so full activation verification is unavailable. No reinstall is requested.')
        if not evidence:
            return result('unverified', 'Component verification is incomplete',
                          'The active component graph or configuration could not be verified. Current components are kept. Check for updates and inspect diagnostics if this remains.', action='check')
        if local_changes:
            return result('unchecked', 'Custom sources kept',
                          'Local source changes are kept as configured and are not replaced automatically. Source details remain available; no repair is required for intentional customization.')
        if evidence.get('packagedRuntime'):
            # A base inventory is not a claim that custom extensions qualify or
            # that retained workers loaded these versions. Keep that boundary
            # visible without turning extension coverage into a global failure.
            if any(row.get('prebuiltUnavailable') for row in state.get('items', [])):
                return result('unchecked', 'Application is up to date',
                              'The packaged components match this application. Custom components are kept separately; no packaged update covers them.')
            return result('current', 'You’re up to date',
                          'The application and its packaged components are up to date. Custom extensions and existing conversations are checked separately.')
        if any(row.get('prebuiltUnavailable') for row in state.get('items', [])):
            # Coverage limits a future replacement, not the verified installation.
            # Current failures, pending effects and missing installed proof keep
            # their own guidance above; source rows retain their exact limitation.
            return result('unchecked', 'Application is up to date',
                          'Your configured components are kept. No packaged component update is available for this setup.')
        if evidence.get('setupRecord'):
            # A new installation: the check found nothing newer, and setup's
            # record still matches. Do not call these components qualified.
            return result('current', 'You’re up to date',
                          'No newer version of the app or its components was found. The components that setup recorded are installed as recorded.')
        return result('current', 'You’re up to date', 'The current application and qualified components are ready.')
    return result('unchecked', 'Check for updates', 'The full desired component state has not been checked.', action='check')


def projection(manager, *, state=None, evidence=None):
    """One selection for publication and passive support reports."""
    state = manager.service.state['updates'] if state is None else state
    evidence = cached_evidence(manager) if evidence is None else evidence
    # Settings mutations invalidate proof immediately without a graph scan on
    # each publication. Only an owner check/activation can establish it again.
    revision = manager.service.state.get('configurationRevision')
    if getattr(manager, '_update_health_configuration_revision', revision) != revision:
        # A known configuration limitation is pending revalidation too. Removing
        # only that limitation must still leave an otherwise quiet projection;
        # a newer failure or uncertain operation keeps its ordinary priority.
        prior = {**evidence, 'configurationChanged': False} if evidence.get('configurationChanged') else evidence
        previous = current(state, prior)
        if previous['status'] in {'current', 'unchecked'}:
            return {'status': 'unchecked', 'title': 'Checking current configuration',
                'detail': 'Update health will refresh against the changed settings. Existing components remain active.',
                'actionRequired': False, 'action': None, 'component': None}
        evidence = {}
    return current(state, evidence,
        explicit_retry=(getattr(manager, '_update_health_configuration_revision', revision) == revision
                        and getattr(manager, '_retained_retry_available', False)),
        connection=(getattr(manager, '_update_connection', None)
                    if getattr(manager, '_update_health_configuration_revision', revision) == revision else None),
        retry_failure=(checked_retry_failure(manager)
                       if getattr(manager, '_update_health_configuration_revision', revision) == revision else None))


def checked_retry_failure(manager):
    """Use the owner check's witness without reading sources on each publication."""
    hold = getattr(manager, '_current_retry_hold', None)
    if not hold:
        return None
    rows, checked_at, attempt, retry, failure = hold
    diagnostics = manager.diagnostics.state
    batch = diagnostics.get('componentPreparation', diagnostics.get('batch', {}))
    if (getattr(manager, 'inventory', None) is rows
            and manager.service.state['updates'].get('lastAttempt') == checked_at
            and batch.get('kind') == 'ecosystem'
            and batch.get('attemptId') == attempt and batch.get('retry') == retry
            and (batch.get('failure') or diagnostics.get('lastFailure') or {}) == failure):
        return failure
    return None


PROOF_UNREAD = {'status': 'working', 'title': 'Checking components',
                'detail': 'Amplifier is checking the components that it uses now.',
                'actionRequired': False, 'action': None, 'component': None}


def publish(manager):
    """Publish current health, retaining progress until a switch reads its proof.

    A selected generation is published before its proof is read. That small
    boundary is progress, not either success or a historical failure. Present
    errors and pending effects still take priority. Only the switch ends it.
    """
    state = manager.service.state['updates']
    value = projection(manager)
    if (getattr(manager, '_update_proof_unread', False) and not state.get('error')
            and state.get('phase') not in {'error', 'interrupted'}
            and not any(state.get(key) is not None for key in ('pendingReplacement', 'pendingRestart'))
            and value['status'] in {'current', 'unchecked', 'unverified'}):
        value = dict(PROOF_UNREAD)
    # One installation outcome; actual service failures and ongoing host work
    # keep their priority. Desktop versions are details, not a second updater.
    native = state.get('nativeUpdate') or {}
    if (value['status'] in {'current', 'unchecked', 'available', 'unverified'} and not value.get('actionRequired')
            and (state.get('launcherRefresh') or {}).get('phase') in {None, 'done'}):
        phase = native.get('status')
        if phase in {'waiting-for-service', 'preparing'}:
            value = {**value, 'status': 'working', 'title': 'Updating Amplifier',
                     'detail': native.get('message', 'Updating this installation.'), 'action': None}
        elif phase in {'ready', 'native-ready'}:
            value = {**value, 'status': 'available', 'title': 'Reopen Amplifier to finish updating',
                     'detail': 'The desktop update is prepared. Open the Amplifier app to finish and restore its windows.',
                     'action': None}
        elif phase == 'unknown':
            value = {**value, 'status': 'unverified', 'title': 'Desktop update needs checking',
                     'detail': native.get('message', 'The original desktop update has not confirmed its result.'),
                     'actionRequired': True, 'action': 'diagnostics'}
    state['currentStatus'] = value


async def refresh(manager):
    """Read the installed proof and the facts beside it; the caller publishes."""
    import asyncio
    revision = manager.service.state.get('configurationRevision')
    evidence = await asyncio.to_thread(packaged_evidence, manager)
    if evidence is None:
        # Nonpackaged installations retain their existing proof owner. Health
        # accepts a package that the record does not name (active_evidence).
        evidence = await asyncio.to_thread(active_evidence, manager, explain_configuration=True,
                                           allow_additions=True)
        if not evidence:
            evidence = await asyncio.to_thread(setup_evidence, manager)
    from .update_sequence import StaleAppSelection, verify_app_selection
    def retry_action():
        try:
            rows = getattr(manager, 'inventory', [])
            verify_app_selection(manager, rows)
            return False, None
        except StaleAppSelection:
            if evidence.get('setupRecord') or evidence.get('packagedRuntime'):
                # Installed inventory does not prove a changed desired
                # configuration. Reuse this already-required witness read.
                evidence['configurationChanged'] = True
            return False, None
        except (OSError, ValueError, TypeError, KeyError):
            if evidence.get('setupRecord'):
                evidence.clear()  # Unreadable current settings prove no completed desired check.
            elif evidence.get('packagedRuntime'):
                evidence['configurationChanged'] = True
            return False, None  # Missing/stale selection proof never offers a retry.
    retry_available, retry_hold = await asyncio.to_thread(retry_action)
    waiting = await asyncio.to_thread(read_connection, manager)
    if revision == manager.service.state.get('configurationRevision'):
        if evidence.get('activationReceipt'):
            if not manager.diagnostics.retain_selected_activation(evidence):
                evidence = {}  # The selection changed during the other awaited reads.
        manager._active_update_evidence = evidence
        manager._update_health_configuration_revision = revision
        manager._retained_retry_available = retry_available
        manager._current_retry_hold = retry_hold
        manager._update_connection = waiting
    else:
        manager._active_update_evidence = {}
        manager._retained_retry_available = False
        manager._current_retry_hold = None
        manager._update_connection = None
