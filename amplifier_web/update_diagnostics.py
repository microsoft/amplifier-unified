"""Credential-free update receipts; never retain subprocess text or arguments."""
from __future__ import annotations

import json
import errno
import math
import os
import re
import sqlite3
import stat
import time
import uuid

PROBE_PREFIX = 'AMPLIFIER_UPDATE_PROBE='
# _retain rotates after one million bytes; one final bounded event may cross it.
ACTIVATION_JOURNAL_LINE_BYTES = 65_536
ACTIVATION_JOURNAL_BYTES = 1_000_000 + ACTIVATION_JOURNAL_LINE_BYTES


def _activation_terminal(records, generation, selected_at):
    """Select one original successful terminal event, never a batch substitute."""
    def timestamp(value):
        return type(value) in (int, float) and math.isfinite(value) and value > 0

    records = [event for event in records if isinstance(event, dict) and event.get('revision') == generation]
    candidates = [event for event in records
        if event.get('kind') == 'ecosystem' and event.get('phase') == 'ecosystem-activation'
        and event.get('status') == 'succeeded' and timestamp(event.get('at'))
        and selected_at <= event['at']
        and all(isinstance(event.get(field), str) and re.fullmatch('[a-f0-9]{32}', event[field])
                for field in ('id', 'attemptId'))]
    if len(candidates) != 1:
        return None
    completion = candidates[0]
    for event in records:
        if event is completion:
            continue
        relevant = (event.get('phase') in {'ecosystem-activation', 'ecosystem-rollback'}
            or event.get('attemptId') == completion['attemptId']
            and event.get('status') in {'failed', 'interrupted'})
        if relevant and (not timestamp(event.get('at')) or event['at'] >= completion['at']):
            return None
    return completion


def _bounded_events(events, generation):
    """Keep the selected activation's original event within the existing fifty."""
    selected = next((event for event in reversed(events)
        if event.get('revision') == generation and event.get('kind') == 'ecosystem'
        and event.get('phase') == 'ecosystem-activation' and event.get('status') == 'succeeded'), None)
    recent = events[-50:]
    if selected is not None and selected not in recent:
        recent = [selected, *recent[-49:]]
    return recent
ERROR_TYPES = {'Exception','Refused','CommandFailure','CommandTimeout','AssertionError','ImportError','ModuleNotFoundError','FileNotFoundError','PermissionError',
               'OSError','RuntimeError','ValueError','TimeoutError','TimeoutExpired','CalledProcessError','SubprocessError','CancelledError','ModuleActivationError',
               'BundleNotFoundError','BundleLoadError','BundleValidationError','BundleDependencyError','HostComponentConflict','AmbiguousBundleReferenceError',
               'ProtectedRuntimeSource','RuntimeDependencyError'}
PREPARATION_REASONS = {'ModuleActivationError':'module-prepare-failed','BundleNotFoundError':'bundle-not-found',
                       'BundleLoadError':'bundle-load-failed','BundleValidationError':'bundle-validation-failed',
                       'BundleDependencyError':'bundle-dependency-failed', 'HostComponentConflict':'host-component-conflict'}
STORAGE_REASONS = {getattr(errno, name): reason for name, reason in {
    'ENOSPC': 'disk-full', 'EDQUOT': 'disk-quota-exceeded',
    'EACCES': 'storage-permission-denied', 'EPERM': 'storage-permission-denied',
    'EROFS': 'read-only-storage'}.items() if hasattr(errno, name)}
INSTALLATION_INTEGRITY_REASONS = {
    'bundle-unlisted-file', 'bundle-missing-file', 'bundle-file-modified',
    'bundle-manifest-mismatch', 'launcher-mismatch', 'native-installer-required',
}
RESTART_READINESS_REASONS = {
    'no-probe-targets', 'probe-connection-failed', 'probe-http-status',
    'probe-invalid-payload', 'readiness-rejected',
    'health-payload-mismatch', 'running-identity-mismatch', 'same-instance',
    'successor-mismatch', 'qualification-mismatch', 'feature-selection-mismatch',
    'replacement-verification-failed', 'settlement-verification-failed',
    'settlement-ack-failed', 'windows-owner-unavailable', 'artifact-mismatch',
}
RECOVERY_REASONS = {'smart-tool-startup-failed', 'smart-tool-update-failed', 'missing-configured-environment', 'incompatible-conversation-loop', 'ai-connection-needed', 'incomplete-conversation-profile', 'protected-runtime-source', 'runtime-source-constraint', 'runtime-source-unbound', 'runtime-source-conflict', 'runtime-source-changed', 'runtime-resolution-mismatch', 'runtime-installed-source-mismatch', *PREPARATION_REASONS.values(), *STORAGE_REASONS.values(), *INSTALLATION_INTEGRITY_REASONS, *RESTART_READINESS_REASONS}
RUNTIME_SOURCE_REASONS = {'protected-runtime-source', 'runtime-source-constraint', 'runtime-source-unbound',
                        'runtime-source-conflict', 'runtime-source-changed', 'runtime-resolution-mismatch',
                        'runtime-installed-source-mismatch'}
RESOLUTION_FIELDS = {'source', 'repository', 'ref', 'subdirectory', 'revision'}
PROBE_STAGES = {'imports','package','assets','login','terminal','complete','prepare','prepared','capabilities','cleanup','worker-imports','restart-readiness'}

def sanitized_application_extras(value):
    """Public optional-feature scope; missing or malformed is unknown, not base."""
    if value is None:
        return None
    from .app_updates import validated_extras
    try:
        return validated_extras(value)
    except (TypeError, ValueError):
        return None


def exception_type(error):
    name=type(error).__name__
    return name if name in ERROR_TYPES else 'Exception'


def failure_location(value):
    # Code identities only: never filenames, source lines, locals or exception text.
    return isinstance(value, str) and len(value) <= 240 and re.fullmatch(
        r'(?:amplifier_web|amplifier_foundation|amplifier_core)(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*:[0-9]{1,7}', value)


def decision_catalog_facts(value):
    """Closed, credential-free child status. Never keep subprocess output/args."""
    if not isinstance(value, dict) or not isinstance(value.get('category'), str) or value['category'] not in {
            'spawn', 'timeout', 'nonzero-exit', 'subprocess-error',
            'oversized-output', 'invalid-json', 'non-object'}:
        return None
    safe = {'category': value['category']}
    for key in ('elapsedMs', 'stdoutBytes'):
        if type(value.get(key)) is int and 0 <= value[key] <= 2**63 - 1:
            safe[key] = value[key]
    if type(value.get('exitCode')) is int and -(2**31) <= value['exitCode'] <= 2**32 - 1:
        safe['exitCode'] = value['exitCode']
    if value.get('osError') in errno.errorcode.values():
        safe['osError'] = value['osError']
    return safe


def exception_facts(error):
    """Fixed OS codes and code location; no error messages or file paths."""
    facts = {'errorType': exception_type(error)}
    current, seen = error, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        detail = getattr(current, 'diagnostic_facts', {})
        if isinstance(detail, dict) and detail.get('reason') in RECOVERY_REASONS and 'reason' not in facts:
            facts['reason'] = detail['reason']
        catalog = decision_catalog_facts(detail.get('decisionCatalog')) if isinstance(detail, dict) else None
        if catalog:
            facts['decisionCatalog'] = catalog
        if isinstance(current, OSError) and current.errno in errno.errorcode:
            facts['osError'] = errno.errorcode[current.errno]
            if current.errno in STORAGE_REASONS:
                facts['reason'] = STORAGE_REASONS[current.errno]
        traceback = current.__traceback__
        while traceback:
            frame = traceback.tb_frame
            location = f"{frame.f_globals.get('__name__', '')}:{frame.f_code.co_name}:{traceback.tb_lineno}"
            if failure_location(location):
                facts['failureLocation'] = location
            traceback = traceback.tb_next
        current = current.__cause__ or current.__context__
    return facts


def failure_guidance(event):
    return {
        'runtime-source-unbound': 'A selected component has no matching source binding for its declared ref and commit. The current components remain active. This does not establish local edits. Share the update diagnostics; do not change refs or remove caches to bypass this check.',
        'runtime-source-conflict': 'Selected declarations name conflicting refs for one component repository. The current components remain active. This does not establish local edits. Share the update diagnostics before changing source configuration.',
        'runtime-source-constraint': 'A protected package source declaration conflicts with the checked update. Current components remain active. This does not establish local edits. Unchanged automatic attempts are paused. A compatible update to the declaring component or a deliberate source-configuration change is needed; do not remove pins or caches to bypass this check.',
        'runtime-resolution-mismatch': 'The prepared component does not match its checked source revision. Current components remain active and unchanged automatic attempts are paused. Check current sources and share the update diagnostics if the mismatch remains.',
        'runtime-installed-source-mismatch': 'A component changed to a different source during update preparation. Amplifier kept the current components active. Check for an app update before retrying; if this happens again, share the update details.',
        'disk-full': 'The update stopped because its destination disk is full. Free space on the computer running Amplifier, then try again.',
        'disk-quota-exceeded': 'The update stopped because its storage quota was reached. Increase the quota or free space, then try again.',
        'storage-permission-denied': 'The update could not access a required file. Review the installation’s file permissions before trying again.',
        'read-only-storage': 'The update destination is read-only. Make the installation writable before trying again.',
        'ai-connection-needed': 'This update needs an AI connection, and the selected conversation profile has none. Nothing was changed. Set up an AI connection in Settings, then update again.',
        'bundle-unlisted-file': 'Extra files were found inside the current installation, so Amplifier could not safely replace it. Your chats and settings are safe. Use Repair installation, then try updating again.',
        'bundle-missing-file': 'Some files in the current installation are missing, so Amplifier could not safely replace it. Your chats and settings are safe. Use Repair installation, then try updating again.',
        'bundle-file-modified': 'Files inside the current installation no longer match their release checksum. Your chats and settings are safe. Use Repair installation, then try updating again.',
        'bundle-manifest-mismatch': 'The current installation manifest no longer matches its recorded release. Your chats and settings are safe. Use Repair installation, then try updating again.',
        'launcher-mismatch': 'Amplifier is running from a different installation than its active launcher. Quit and reopen Amplifier (or use Repair installation), then try updating again.',
        'native-installer-required': 'This update requires a newer Amplifier desktop installer. Re-run the Amplifier installer to update; your chats and settings are kept.',
    }.get(event.get('reason') or event.get('probe', {}).get('reason'))


def probe_failure(error, stage):
    facts={'ok':False, **exception_facts(error)}
    detail = getattr(error, 'diagnostic_facts', {})
    if detail.get('reason') in RECOVERY_REASONS:
        facts['reason'] = detail['reason']
    if (isinstance(detail.get('package'), str) and len(detail['package']) <= 128
            and re.fullmatch(r'amplifier-[a-z0-9]+(?:-[a-z0-9]+)*', detail['package'])):
        facts['package'] = detail['package']
    from .reset import repository_auth_failure
    current, seen = error, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        detail = "\n".join(str(value or "") for value in (current, getattr(current, "stderr", None), getattr(current, "stdout", None)))
        if 'github.com' in detail.lower() and repository_auth_failure(detail):
            facts['repositoryAccessFailure'] = True
        current = current.__cause__ or current.__context__
    reason=PREPARATION_REASONS.get(type(error).__name__) if stage=='prepare' else None
    traceback = error.__traceback__
    while traceback:
        frame = traceback.tb_frame
        module = frame.f_globals.get('__name__', '')
        function = frame.f_code.co_name
        location = f'{module}:{function}:{traceback.tb_lineno}'
        if failure_location(location):
            facts['failureLocation'] = location
        if stage == 'prepare' and isinstance(error, ValueError):
            if (module, function) == ('amplifier_web.host.config', 'substitute'):
                reason = 'missing-configured-environment'
            elif (module, function) == ('amplifier_web.host.session', 'live_plan'):
                reason = 'incompatible-conversation-loop'
        traceback = traceback.tb_next
    if reason and 'reason' not in facts:facts['reason']=reason
    return facts


def probe_record(output):
    if isinstance(output,bytes):output=output.decode(errors='replace')
    records=[]
    for line in output.splitlines():
        if not line.startswith(PROBE_PREFIX) or len(line)>8192:continue
        try:value=json.loads(line[len(PROBE_PREFIX):])
        except ValueError:continue
        if not isinstance(value,dict):continue
        safe={key:value[key] for key in ('ok','isolated','packageInEnvironment','frontendPresent','loginAvailable','standalone','providersPresent','cliAbsent','dependenciesPrepared','workerImportsAvailable','repositoryAccessFailure') if type(value.get(key)) is bool}
        if isinstance(value.get('stage'),str) and value['stage'] in PROBE_STAGES:safe['stage']=value['stage']
        if isinstance(value.get('errorType'),str) and value['errorType'] in ERROR_TYPES:safe['errorType']=value['errorType']
        if isinstance(value.get('reason'),str) and value['reason'] in RECOVERY_REASONS:safe['reason']=value['reason']
        if isinstance(value.get('package'),str) and len(value['package']) <= 128 and re.fullmatch(r'amplifier-[a-z0-9]+(?:-[a-z0-9]+)*',value['package']):safe['package']=value['package']
        if failure_location(value.get('failureLocation')):safe['failureLocation']=value['failureLocation']
        if value.get('osError') in errno.errorcode.values():safe['osError']=value['osError']
        catalog = decision_catalog_facts(value.get('decisionCatalog'))
        if catalog:safe['decisionCatalog']=catalog
        for key in ('version','pythonVersion'):
            if isinstance(value.get(key),str) and re.fullmatch(r'\d+\.\d+\.\d+',value[key]):safe[key]=value[key]
        for key in ('elapsedMs', 'sources', 'packages', 'resolverTransactions', 'profileIndex', 'httpStatus'):
            if type(value.get(key)) is int and value[key]>=0:safe[key]=value[key]
        if 'ok' in safe:records.append(safe)
    return records[-1] if records else None


def command_facts(stdout,stderr,returncode,duration):
    facts={'exitCode':returncode,'durationMs':round(duration*1000),'stdoutBytes':len(stdout),'stderrBytes':len(stderr)}
    probe=probe_record(stdout)
    if probe:facts['probe']=probe
    # Only a fixed exception class, never the following message or traceback.
    classes=re.findall(rb'^([A-Za-z]+Error):',stderr,re.MULTILINE)
    if classes:
        name=classes[-1].decode('ascii')
        if name in ERROR_TYPES:facts['errorType']=name
    return facts


def command_attempts(value):
    """Closed exported facts for each physical attempt; never arbitrary text."""
    if not isinstance(value, list):
        return []
    attempts = []
    for row in value[:2]:
        if not isinstance(row, dict):
            continue
        safe = {key: row[key] for key in ('exitCode', 'durationMs', 'stdoutBytes', 'stderrBytes')
                if type(row.get(key)) is int and
                (-(2**31) if key == 'exitCode' else 0) <= row[key] < 10**15}
        for key in ('timedOut', 'stdoutTruncated', 'stderrTruncated', 'outputLimitExceeded'):
            if type(row.get(key)) is bool:
                safe[key] = row[key]
        if isinstance(row.get('errorType'), str) and row['errorType'] in ERROR_TYPES:
            safe['errorType'] = row['errorType']
        if safe:
            attempts.append(safe)
    return attempts


class CommandBytes(bytes):
    def __new__(cls, value, facts):
        result = super().__new__(cls, value)
        result.diagnostic_facts = facts
        return result


class CommandOutput(str):
    def __new__(cls,value,facts=None):
        result=super().__new__(cls,value);result.diagnostic_facts=facts or {};return result
    def __deepcopy__(self,memo):return str(self)


class CommandFailure(RuntimeError):
    def __init__(self,facts):
        super().__init__('Update command failed; see its sanitized diagnostic receipt')
        self.diagnostic_facts=facts


class CommandTimeout(TimeoutError):
    def __init__(self,duration):
        super().__init__('Update command exceeded its time limit')
        self.diagnostic_facts={'durationMs':round(duration*1000),'errorType':'TimeoutError','timedOut':True}


class UpdateDiagnostics:
    """Small state overview plus bounded private JSONL, with a collector seam."""
    def __init__(self,manager):
        self.manager=manager
        self.state=manager.service.state['updates'].setdefault('diagnostics',{'events':[]})
        self.state.setdefault('events',[])
        self.path=manager.directory/'diagnostics.jsonl'
        from .update_health import retain_preparation
        retain_preparation(self.state)
        # Earlier failure groups and review receipts may remain in saved state.
        # They are diagnostic history only; current health has no incident ledger.

    def retained_activation(self, generation, *, selected_at, qualified_at):
        """Read an original completion, not reconstruct a lost batch or start.

        Only the installed-proof reader calls this, when its short completion
        summary no longer names the selection. The two existing journals are
        bounded, and unchanged file identities reuse the result (including
        absence). No receipt is restored, extended or written by this read.
        """
        def timestamp(value):
            return type(value) in (int, float) and math.isfinite(value) and value > 0

        if (not isinstance(generation, str) or not re.fullmatch('[a-f0-9]{32}', generation)
                or not timestamp(qualified_at) or not timestamp(selected_at)
                or qualified_at > selected_at):
            return None
        retained = _activation_terminal(self.state.get('events', []), generation, selected_at)
        if retained is not None:
            return dict(retained)
        paths = (self.path.with_suffix('.previous.jsonl'), self.path)

        def signature():
            result = []
            for path in paths:
                try:
                    value = path.lstat()
                except FileNotFoundError:
                    result.append(None)
                    continue
                if not stat.S_ISREG(value.st_mode):
                    raise ValueError('Update journal is not a regular file')
                result.append((value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns))
            return tuple(result)

        try:
            files = signature()
            selected_events = [event for event in self.state.get('events', [])
                               if isinstance(event, dict) and event.get('revision') == generation]
            key = (generation, selected_at, qualified_at, files,
                   json.dumps(selected_events, sort_keys=True, separators=(',', ':')))
            cached = getattr(self, '_retained_activation_cache', None)
            if cached is not None and cached[0] == key:
                return dict(cached[1]) if cached[1] else None
            records = []
            for path, expected in zip(paths, files):
                if expected is None:
                    continue
                if expected[2] > ACTIVATION_JOURNAL_BYTES:
                    raise ValueError('Update journal exceeds its read bound')
                flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
                fd = os.open(path, flags)
                with os.fdopen(fd, 'rb') as stream:
                    opened = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(opened.st_mode)
                            or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != expected):
                        raise ValueError('Update journal changed during open')
                    raw = stream.read(ACTIVATION_JOURNAL_BYTES + 1)
                    closed = os.fstat(stream.fileno())
                    if (len(raw) > ACTIVATION_JOURNAL_BYTES
                            or (closed.st_dev, closed.st_ino, closed.st_size, closed.st_mtime_ns) != expected
                            or raw and not raw.endswith(b'\n')):
                        raise ValueError('Update journal changed or is incomplete')
                for line in raw.splitlines():
                    if not line or len(line) > ACTIVATION_JOURNAL_LINE_BYTES:
                        raise ValueError('Update journal event exceeds its read bound')
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError('Invalid update journal event')
                    if event.get('revision') == generation:
                        records.append(event)
            if signature() != files:
                return None
            # A publication may have saved an outcome even when journal storage
            # failed. Include those original events, deduplicating only equality.
            records.extend(event for event in selected_events if event not in records)
            completion = _activation_terminal(records, generation, selected_at)
            self._retained_activation_cache = (key, completion)
            return dict(completion) if completion else None
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            # Cache a refusal only while the same files still name this read.
            try:
                if 'key' in locals() and signature() == files:
                    self._retained_activation_cache = (key, None)
            except (OSError, ValueError):
                pass
            return None

    def retain_selected_activation(self, evidence):
        """Rehydrate only the bounded event projection after installed proof."""
        from .updates import active_release
        event = evidence.get('activationReceipt')
        generation = evidence.get('generation')
        if (not isinstance(event, dict) or generation != self.manager.service.state['updates'].get('release')
                or event.get('revision') != generation or event.get('at') != evidence.get('verifiedAt')
                or event.get('attemptId') != evidence.get('attemptId')):
            return False
        try:
            if active_release(self.manager.home) != evidence.get('activationSelection'):
                return False
        except (OSError, ValueError, TypeError):
            return False
        events = self.state.get('events', [])
        if event not in events:
            # The original journal stays untouched. A restored display projection
            # retains this exact event just as an ordinary record() would.
            self.state['events'] = _bounded_events([event, *events], generation)
        return True

    def begin(self,kind,revision=None,attempt_id=None,*,tier=None,components=(),application_extras=None,expected_version=None):
        from .update_health import retain_preparation
        retain_preparation(self.state)
        identity=attempt_id if isinstance(attempt_id,str) and re.fullmatch(r'[a-f0-9]{32}',attempt_id) else uuid.uuid4().hex
        self.state.update(attemptId=identity,kind=kind)
        if revision and re.fullmatch(r'[a-f0-9]{32,40}',revision):self.state['revision']=revision
        else:self.state.pop('revision',None)
        self._expected_version = (
            expected_version.removeprefix('v')
            if kind == 'application' and isinstance(expected_version, str)
            and re.fullmatch(r'v?\d+\.\d+\.\d+', expected_version)
            else None
        )
        # Public batch names are repository/package slugs, never arguments,
        # workspaces, credential-bearing URLs or exception messages.
        names=sorted({name for name in components if isinstance(name,str) and
                      re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}',name)})
        # Recovery needs the complete scope. Only the UI preview truncates names.
        self.state['batch']={'attemptId':identity,'kind':kind,'tier':tier if tier in {'included','other'} else kind,
                             'startedAt':time.time(),'components':names,'componentCount':len(names)}
        extras = sanitized_application_extras(application_extras) if kind == 'application' else None
        if extras is not None:
            self.state['batch']['applicationExtras'] = extras
        self.manager.service.state['updates'].pop('probeProgress',None)
        return identity

    def record(self,phase,status,*,preserve_last_failure=False,**facts):
        prior_failure=self.state.get('lastFailure') if preserve_last_failure else None
        event={'id':uuid.uuid4().hex,'at':time.time(),'attemptId':self.state.get('attemptId'),
               'kind':self.state.get('kind'),'phase':phase,'status':status}
        if self.state.get('revision'):event['revision']=self.state['revision']
        if event['kind'] == 'application':
            extras = sanitized_application_extras(self.state.get('batch', {}).get('applicationExtras'))
            if extras is not None:
                event['applicationExtras'] = extras
        if isinstance(facts.get('reason'),str) and facts['reason'] in RECOVERY_REASONS:event['reason']=facts['reason']
        if isinstance(facts.get('resolutionMismatches'), list):
            fields = sorted({value for value in facts['resolutionMismatches']
                             if isinstance(value, str) and value in RESOLUTION_FIELDS})
            if fields:event['resolutionMismatches'] = fields
        for key in ('component', 'installationId', 'targetInstallationId'):
            value = facts.get(key)
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', value):event[key] = value
        if isinstance(facts.get('package'),str) and re.fullmatch(r'amplifier-[a-z0-9]+(?:-[a-z0-9]+)*',facts['package']) and len(facts['package'])<=128:
            event['package']=facts['package']
        for key in ('durationMs','exitCode','stdoutBytes','stderrBytes'):
            if type(facts.get(key)) is int:event[key]=facts[key]
        if isinstance(facts.get('errorType'),str) and facts['errorType'] in ERROR_TYPES:event['errorType']=facts['errorType']
        if facts.get('osError') in errno.errorcode.values():event['osError']=facts['osError']
        if failure_location(facts.get('failureLocation')):event['failureLocation']=facts['failureLocation']
        if type(facts.get('timedOut')) is bool:event['timedOut']=facts['timedOut']
        if type(facts.get('anonymousRetry')) is bool:event['anonymousRetry']=facts['anonymousRetry']
        if facts.get('gitCacheRetry') is True:event['gitCacheRetry']=True
        attempts = command_attempts(facts.get('commandAttempts'))
        if attempts:event['commandAttempts'] = attempts
        for key in ('stdoutTruncated', 'stderrTruncated', 'outputLimitExceeded'):
            if type(facts.get(key)) is bool:event[key] = facts[key]
        if facts.get('localDetailStatus') in ('saved', 'unavailable'):
            event['localDetailStatus'] = facts['localDetailStatus']
            if type(facts.get('localDetailSlot')) is int and 0 <= facts['localDetailSlot'] < 16:
                event['localDetailSlot'] = facts['localDetailSlot']
        if isinstance(facts.get('commandId'),str) and re.fullmatch(r'[a-f0-9]{32}',facts['commandId']):event['commandId']=facts['commandId']
        for key in ('expectedVersion','observedVersion'):
            if isinstance(facts.get(key),str) and re.fullmatch(r'\d+\.\d+\.\d+',facts[key]):event[key]=facts[key]
        if (event['kind'] == 'application' and 'expectedVersion' not in event
                and isinstance(getattr(self, '_expected_version', None), str)):
            event['expectedVersion'] = self._expected_version
        for key in ('expectedRevision','observedRevision'):
            if isinstance(facts.get(key),str) and re.fullmatch(r'[a-f0-9]{40}',facts[key]):event[key]=facts[key]
        if isinstance(facts.get('probe'),dict):
            probe=probe_record(PROBE_PREFIX+json.dumps(facts['probe']))
            if probe:event['probe']=probe
        self.state['events'] = _bounded_events(self.state['events'] + [event],
                                             self.manager.service.state['updates'].get('release'))
        self.state['latest']=event
        if status=='succeeded' and phase in {'ecosystem-activation','smart-tools-complete','smart-tools-partial','restart-ack'}:
            batch=self.state.get('batch',{})
            if batch.get('attemptId')==event['attemptId']:
                completed={**batch,'completedAt':event['at'],'phase':phase}
                if event.get('revision'):
                    completed['revision'] = event['revision']
                if phase in {'smart-tools-complete','smart-tools-partial'}:
                    activated=batch.get('activatedComponents',[])
                    completed.update(components=activated[:5],componentCount=len(activated))
                # Smart Tools may activate separately within one attempt.
                prior=[row for row in self.state.get('completedBatches',[]) if row.get('attemptId')!=event['attemptId']]
                self.state['completedBatches']=(prior+[completed])[-8:]
        if status in {'failed','interrupted'}:
            if status=='interrupted' and self.state.get('lastFailure',{}).get('attemptId')==event['attemptId'] and self.state.get('lastFailure',{}).get('status')=='failed':
                prior_failure=self.state['lastFailure']
            self.state['lastFailure']=prior_failure if prior_failure is not None else event
        self._retain(event)
        return event

    def _retain(self, event):
        collector=getattr(self.manager.service,'diagnostics',None)
        if collector:
            try:
                collector.record('updates',{'event':'update:'+event['phase'],'data':event})
            except Exception:pass
        # The general collector may be disabled or retain metadata only. Keep
        # the already-sanitized original in the existing bounded update journal.
        try:
            if self.path.exists() and self.path.stat().st_size>1_000_000:
                old=self.path.with_suffix('.previous.jsonl');os.replace(self.path,old)
            fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
            with os.fdopen(fd,'a') as stream:
                os.fchmod(stream.fileno(),0o600)
                stream.write(json.dumps(event,separators=(',',':'))+'\n')
        except OSError:
            self.state['storageUnavailable']=True
        try:self.manager.service._save_changes(globals={'updates'})
        except (OSError,sqlite3.Error):self.state['storageUnavailable']=True
        return event

    def clear_failure(self):
        self.state.pop('lastFailure',None)
        self.manager.service.state['updates']['error']=None

    def sync(self,phase,operation,*args,**kwargs):
        command_id=uuid.uuid4().hex
        self.record(phase,'started',commandId=command_id)
        started=time.monotonic()
        try:result=operation(*args,**kwargs)
        except Exception as error:
            self.record(phase,'failed',commandId=command_id,**{**exception_facts(error),'durationMs':round((time.monotonic()-started)*1000)})
            raise
        self.record(phase,'succeeded',commandId=command_id,durationMs=round((time.monotonic()-started)*1000))
        return result

    async def run(self,phase,operation,*args,_context=None,**kwargs):
        from .update_command_details import retain
        command_id=uuid.uuid4().hex
        context = _context or {}
        self.record(phase,'started',commandId=command_id,**context)
        started=time.monotonic()
        try:result=await operation(*args,**kwargs)
        except BaseException as error:
            facts={'durationMs':round((time.monotonic()-started)*1000),
                   **getattr(error,'diagnostic_facts',{}), **exception_facts(error)}
            facts.update(retain(self, error, command_id, phase))
            self.record(phase,'interrupted' if type(error).__name__=='CancelledError' else 'failed',commandId=command_id,**{**context,**facts})
            raise
        facts={'durationMs':round((time.monotonic()-started)*1000)}
        facts.update(getattr(result,'diagnostic_facts',{}))
        facts.update(retain(self, result, command_id, phase))
        if isinstance(result,(str,bytes)):
            probe=probe_record(result)
            if probe:facts['probe']=probe
        self.record(phase,'succeeded',commandId=command_id,**{**context,**facts})
        return result
