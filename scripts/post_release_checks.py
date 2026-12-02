"""Verify published release identity/bytes and track asynchronous check failures.

Only the reporting job receives issue-write permission. This script never
publishes, replaces assets, changes tags, or installs anything on a shared host.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import io
from itertools import count
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

CHECKS = ('resolve', 'installed-package', 'readiness', 'python', 'browser', 'integrations')
SMOKE_CHECKS = ('resolve', 'installed-package')
REPOSITORY = 'microsoft/amplifier-unified'
PUBLISHER = '.github/workflows/release.yml'
CANDIDATE_ARTIFACT = 'host-source-resolution'
CANDIDATE_UPLOAD = 'Retain selected candidate and qualified host dependency evidence'


def gh(*args, payload=None):
    command = ['gh', *args]
    if payload is not None:
        command += ['--input', '-']
    result = subprocess.check_output(command, input=None if payload is None else json.dumps(payload), text=True)
    return json.loads(result) if result.strip() else None


def stable_version(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d+\.\d+\.\d+', value):
        raise ValueError('Expected a stable release version')
    return value


def positive_id(value):
    if not isinstance(value, (str, int)) or not re.fullmatch(r'[1-9][0-9]*', str(value)):
        raise ValueError('Expected a positive integer run, attempt or artifact ID')
    return int(value)


def run_status(run_id, attempt=None):
    """Read the jobs of one publisher or verification attempt without fetching logs."""
    prefix = f'repos/{REPOSITORY}/actions/runs/{positive_id(run_id)}'
    run = gh('api', prefix if attempt is None else f'{prefix}/attempts/{positive_id(attempt)}')
    actual = positive_id(run['run_attempt'])
    jobs = []
    skipped = 0
    for number in count(1):
        page = gh('api', f'{prefix}/attempts/{actual}/jobs?per_page=100&page={number}')
        for job in page['jobs']:
            state = job['conclusion'] or job['status']
            if state == 'skipped':
                skipped += 1
                continue
            row = {'job': job['name'], 'state': state, 'url': job['html_url']}
            if job['status'] == 'completed' and job['started_at'] and job['completed_at']:
                elapsed = datetime.fromisoformat(job['completed_at']) - datetime.fromisoformat(job['started_at'])
                row['seconds'] = int(elapsed.total_seconds())
            steps = [step['name'] for step in job.get('steps', [])
                     if step['status'] == 'in_progress' or step['conclusion'] in
                     ('failure', 'timed_out', 'action_required', 'cancelled')]
            if steps:
                row['steps'] = steps
            jobs.append(row)
        if not page['jobs'] or len(jobs) + skipped >= page['total_count']:
            break
    return {'workflow': run['name'], 'workflowHead': run['head_sha'], 'attempt': actual,
            'url': f'{run["html_url"]}/attempts/{actual}', 'state': run['conclusion'] or run['status'],
            'jobs': jobs, 'skippedJobs': skipped}


def verify_publication_run(run, repository, run_id, attempt=None):
    if (repository != REPOSITORY or type(run.get('id')) is not int or run.get('id') != run_id
            or (run.get('repository') or {}).get('full_name') != repository
            or (run.get('head_repository') or {}).get('full_name') != repository
            or run.get('head_branch') != 'main' or run.get('path') != PUBLISHER
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or not re.fullmatch(r'[0-9a-f]{40}', str(run.get('head_sha', '')))):
        raise ValueError('Not the requested successful canonical main publisher run')
    if type(run.get('run_attempt')) is not int:
        raise ValueError('Unknown publisher attempt')
    actual_attempt = positive_id(run.get('run_attempt'))
    if attempt is not None and actual_attempt != attempt:
        raise ValueError('Publisher attempt differs from the requested attempt')
    return actual_attempt


def publisher_jobs(repository, run):
    pages = gh('api', '--paginate', '--slurp',
               f'repos/{repository}/actions/runs/{run["id"]}/jobs?filter=all&per_page=100')
    return [job for page in pages for job in page['jobs']]


def publication_status(run, jobs):
    """A successful preparation is not publication; inspect the actual owner job."""
    applicable = []
    for job in jobs:
        if job.get('name') != 'release':
            continue
        attempt = job.get('run_attempt')
        if (job.get('run_id') != run['id'] or job.get('head_sha') != run['head_sha']
                or type(attempt) is not int or attempt < 1):
            raise ValueError('Unknown release job publisher identity or attempt')
        if attempt <= run['run_attempt']:
            applicable.append(job)
    if not applicable:
        raise ValueError('Missing applicable release job attempt')
    latest = max(job['run_attempt'] for job in applicable)
    matching = [job for job in applicable if job['run_attempt'] == latest]
    if len(matching) != 1:
        raise ValueError('Ambiguous release job attempt')
    # The exact publisher run/attempt is already completed and successful.
    # GitHub can retain an in_progress job status after recording its terminal
    # conclusion; use that outcome rather than the redundant progress field.
    conclusion = matching[0].get('conclusion')
    if conclusion == 'skipped':
        return 'not-published'
    if conclusion != 'success':
        raise ValueError('Release job did not succeed')
    return 'published'


def confirmed_publisher(repository, run, run_id):
    attempt = verify_publication_run(run, repository, run_id)
    exact = gh('api', f'repos/{repository}/actions/runs/{run_id}/attempts/{attempt}')
    verify_publication_run(exact, repository, run_id, attempt)
    if exact['head_sha'] != run['head_sha']:
        raise ValueError('Publisher head changed between run and attempt')
    return {**exact, 'publication_status': publication_status(exact, publisher_jobs(repository, exact))}


def resolve_publication(repository, event_name, ref, event):
    """Pin an API-confirmed attempt; never silently switch an automatic event."""
    if repository != REPOSITORY:
        raise ValueError('Post-release verification requires the canonical repository')
    if event_name == 'workflow_dispatch':
        if ref != 'refs/heads/main':
            raise ValueError('Manual post-release verification requires main')
        run_id = positive_id(event.get('inputs', {}).get('publication_run_id'))
        run = gh('api', f'repos/{repository}/actions/runs/{run_id}')
    elif event_name == 'schedule':
        if ref != 'refs/heads/main':
            raise ValueError('Nightly verification requires main')
        # Preparation-only runs can be newer than the actual publisher. Skip
        # only a verified skipped release job, never missing/failed evidence.
        for number in count(1):
            runs = gh('api', f'repos/{repository}/actions/workflows/release.yml/runs'
                      f'?branch=main&status=success&per_page=100&page={number}')['workflow_runs']
            for run in runs:
                exact = confirmed_publisher(repository, run, positive_id(run.get('id')))
                if exact['publication_status'] == 'published':
                    return exact
            if len(runs) < 100:
                break
        raise ValueError('No successful publisher is available for nightly verification')
    elif event_name == 'workflow_run':
        run = event['workflow_run']
        run_id = positive_id(run.get('id'))
    else:
        raise ValueError('Unsupported post-release event')
    return confirmed_publisher(repository, run, run_id)


def candidate_artifact(run, jobs, artifacts):
    # A successful partial rerun can reuse an earlier prepare. Select the latest
    # prepare at/before the publication attempt BEFORE checking its outcome:
    # a failed newer prepare must never fall back to an older successful one.
    applicable = []
    for job in jobs:
        if job.get('name') != 'prepare':
            continue
        attempt = job.get('run_attempt')
        if (job.get('run_id') != run['id'] or job.get('head_sha') != run['head_sha']
                or type(attempt) is not int or attempt < 1):
            raise ValueError('Unknown prepare job publisher identity or attempt')
        if attempt <= run['run_attempt']:
            applicable.append(job)
    if not applicable:
        raise ValueError('Missing applicable prepare job attempt')
    prepare_attempt = max(job['run_attempt'] for job in applicable)
    matching = [job for job in applicable if job['run_attempt'] == prepare_attempt]
    if (len(matching) != 1 or matching[0].get('status') != 'completed'
            or matching[0].get('conclusion') != 'success'):
        raise ValueError(f'Ambiguous or unsuccessful prepare job attempt {prepare_attempt}')
    # The publisher's artifact name predates attempt suffixes. GitHub's artifact
    # list is run-wide, not attempt-scoped. Bind its creation to the successful
    # upload step from the selected prepare attempt, then download only that ID.
    uploads = [step for step in matching[0].get('steps', []) if step.get('name') == CANDIDATE_UPLOAD
               and step.get('status') == 'completed' and step.get('conclusion') == 'success']
    if len(uploads) != 1:
        raise ValueError('Missing successful candidate upload step')
    start = datetime.fromisoformat(uploads[0]['started_at'])
    end = datetime.fromisoformat(uploads[0]['completed_at'])
    if start.tzinfo is None or end.tzinfo is None or start > end:
        raise ValueError('Unknown candidate upload window')
    candidates = []
    for artifact in artifacts:
        if artifact.get('name') != CANDIDATE_ARTIFACT:
            continue
        source = artifact.get('workflow_run') or {}
        if source.get('id') != run['id'] or source.get('head_sha') != run['head_sha']:
            raise ValueError('Candidate artifact belongs to a different publisher')
        created = datetime.fromisoformat(artifact['created_at'])
        if created.tzinfo is None:
            raise ValueError('Unknown candidate artifact creation time')
        if start <= created <= end:
            candidates.append(artifact)
    if len(candidates) != 1:
        raise ValueError('Missing or ambiguous candidate artifact for publisher attempt')
    artifact = candidates[0]
    positive_id(artifact.get('id'))
    if artifact.get('expired') is not False:
        raise ValueError('Candidate artifact is expired or unavailable')
    return artifact


def load_candidate(repository, run):
    prefix = f'repos/{repository}/actions'
    # filter=all includes earlier executions; the default latest and the
    # attempt-specific endpoint can omit prepare after a failed-jobs-only rerun.
    jobs = publisher_jobs(repository, run)
    pages = gh('api', '--paginate', '--slurp', f'{prefix}/runs/{run["id"]}/artifacts?per_page=100')
    artifact = candidate_artifact(run, jobs, [item for page in pages for item in page['artifacts']])
    data = subprocess.check_output(['gh', 'api', f'{prefix}/artifacts/{positive_id(artifact["id"])}/zip'])
    if artifact.get('digest') != 'sha256:' + hashlib.sha256(data).hexdigest():
        raise ValueError('Candidate artifact digest mismatch')
    # Read only the record; never extract archive paths into the checkout.
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.namelist().count('candidate.json') != 1 or archive.getinfo('candidate.json').file_size > 1_000_000:
            raise ValueError('Missing, duplicate or oversized candidate record')
        candidate = json.loads(archive.read('candidate.json'))
    if not isinstance(candidate, dict):
        raise ValueError('Candidate must be an object')
    return candidate


RELEASE_FIELDS = 'tagName,isDraft,isPrerelease,publishedAt'


def newest_published_release(repository):
    """Return the stable published release with the highest version.

    GitHub's "latest" marker does not name it: independent platform delivery
    publishes each application with latest=false, and the marker stays on the
    earlier compatibility bridge. An older repair release published later is
    not the newest either, so compare versions, not publication order.
    """
    rows = gh('release', 'list', '--repo', repository, '--limit', '100', '--json', RELEASE_FIELDS)
    stable = [row for row in rows or []
              if isinstance(row, dict) and row.get('isDraft') is False and row.get('isPrerelease') is False
              and isinstance(row.get('tagName'), str) and re.fullmatch(r'v\d+\.\d+\.\d+', row['tagName'])]
    if not stable:
        raise ValueError('No stable published release is available for nightly verification')
    return max(stable, key=lambda row: tuple(map(int, row['tagName'][1:].split('.'))))


def resolve_candidate(candidate, release, tag_revision):
    version = stable_version(candidate.get('version'))
    revision = candidate.get('revision', '')
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Expected an immutable release revision')
    if (release.get('tagName') != 'v' + version or release.get('isDraft') is not False
            or release.get('isPrerelease') is not False or not release.get('publishedAt')):
        raise ValueError('Candidate has no matching published stable release')
    if tag_revision != revision:
        raise ValueError('Published tag differs from the qualified candidate')
    return {'version': version, 'tag': 'v' + version, 'revision': revision}


def published_revision(repository, tag):
    obj = gh('api', f'repos/{repository}/git/ref/tags/{tag}')['object']
    for _ in range(4):
        if obj['type'] == 'commit':
            return obj['sha']
        if obj['type'] != 'tag':
            break
        obj = gh('api', f'repos/{repository}/git/tags/{obj["sha"]}')['object']
    raise ValueError('Release tag does not resolve to a commit')


def release_checksums(destination, version):
    """Read the exact supported inventory before selecting another download."""
    version = stable_version(version)
    expected = {f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz'}
    common = f'amplifier-application-{version}.zip'
    checksum_file = destination / 'SHA256SUMS'
    if checksum_file.is_symlink() or checksum_file.stat().st_size > 64 * 1024:
        raise ValueError('Invalid release checksum manifest')
    entries = {}
    native = {}
    windows_names = {f'AmplifierUnifiedSetup-{version}-windows-x64.exe', 'AmplifierUnifiedSetup-windows-x64.exe',
                     'windows-consumer-plan.json', 'windows-consumer-release.json', 'WINDOWS_SHA256SUMS'}
    windows = set()
    for line in checksum_file.read_text().splitlines():
        parts = line.split()
        if len(parts) != 2:
            raise ValueError('Malformed release checksum entry')
        checksum, name = parts
        if name in entries or not re.fullmatch(r'[0-9a-f]{64}', checksum):
            raise ValueError('Unexpected or duplicate release checksum entry')
        if name in windows_names:
            windows.add(name)
        elif name not in expected and name not in {common, 'complete-hosts.json'}:
            match = re.fullmatch(r'amplifier-unified-' + re.escape(version)
                + r'-(darwin|linux|windows)-(aarch64|x86_64)\.(zip|manifest\.json|signing\.json|notary\.json)', name)
            if match is None:
                raise ValueError('Unexpected release checksum asset name')
            system, architecture, suffix = match.groups()
            if suffix in {'signing.json', 'notary.json'} and system != 'darwin':
                raise ValueError('Unexpected native signing receipt target')
            native.setdefault((system, architecture), set()).add(suffix)
        entries[name] = checksum
    if not expected <= entries.keys():
        raise ValueError('Published checksums do not cover both distributions')
    if bool(native) != ('complete-hosts.json' in entries) or any(
            suffixes not in ({'zip', 'manifest.json'}, {'zip', 'manifest.json', 'signing.json', 'notary.json'})
            for suffixes in native.values()):
        raise ValueError('Incomplete native release checksum inventory')
    if windows and (windows != windows_names or native.get(('windows', 'x86_64')) != {'zip', 'manifest.json'}):
        raise ValueError('Complete Windows setup checksum inventory is missing its original host or assets')
    if common in entries:
        expected.add(common)
    return expected, entries


def verify_downloads(destination, version, *, revision=None):
    expected, entries = release_checksums(destination, version)
    verified = {name: entries[name] for name in sorted(expected)}
    for name, checksum in verified.items():
        path = destination / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('Published distributions must be regular files')
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum:
                raise ValueError(f'Published asset checksum mismatch: {name}')
    common = f'amplifier-application-{version}.zip'
    if common in verified:
        if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{40}', revision):
            raise ValueError('Common application verification requires the immutable release revision')
        # Use the selected checkout's canonical, standard-library-only verifier,
        # never execute code from either downloaded application artifact.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from amplifier_web.consumer_composition import verify_application
        verify_application(destination / f'amplifier_unified-{version}-py3-none-any.whl',
                           destination / common, version=version, revision=revision)
    report = {'version': version, 'assets': verified, 'verified': True,
              'scope': 'application-artifacts' if common in verified else 'python-distributions',
              'commonApplicationVerified': common in verified, 'nativeBytesVerified': False,
              'additionalChecksums': {name: value for name, value in entries.items() if name not in expected}}
    if common in verified:
        report['revision'] = revision
    (destination / 'verification.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def nightly_verdicts(directory, revision):
    """Read only small verdicts of this run's selected release, latest attempt per part."""
    expected = [('readiness', None), *[('browser', f'{n}/4') for n in range(1, 5)],
                *[('python', f'{n}/6') for n in range(1, 7)]]
    selected = {}
    pattern = re.compile(r'nightly-verdict-(readiness|browser|python)(?:-(\d+))?-'
                         + re.escape(revision) + r'-(\d+)')
    for path in Path(directory).glob('*/verdict.json'):
        match = pattern.fullmatch(path.parent.name)
        if not match:
            continue
        lane, part, attempt = match.groups()
        key = (lane, None if part is None else f'{part}/{4 if lane == "browser" else 6}')
        if key in expected and int(attempt) > selected.get(key, (0, None))[0]:
            selected[key] = int(attempt), path
    rows = []
    for lane, part in expected:
        try:
            _, path = selected[(lane, part)]
            if path.stat().st_size > 1024 * 1024:
                raise ValueError('verdict exceeds one MiB')
            row = json.loads(path.read_text())
            if (row['schemaVersion'] != 1 or row['lane'] != lane or row['part'] != part
                    or type(row['complete']) is not bool
                    or not isinstance(row['problems'], list)
                    or not isinstance(row['recovered'], list)
                    or not isinstance(row['changedOnSecondRun'], dict)
                    or not isinstance(row['failedAsNamed'], list) or not isinstance(row['unstable'], dict)
                    or not all(isinstance(pair, list) and len(pair) == 2
                               and all(isinstance(value, str) for value in pair) for pair in row['problems'])
                    or not all(isinstance(name, str) for name in row['recovered'])
                    or not all(isinstance(name, str) and isinstance(pair, list) and len(pair) == 2
                               and all(isinstance(value, str) for value in pair)
                               for name, pair in row['changedOnSecondRun'].items())):
                raise ValueError('verdict identity or result fields do not match')
            # Older checked-out releases already retain these original pairs.
            # A red job or verdict remains red regardless of this diagnosis.
            row['newlyUnstable'] = [name for name, pair in row['changedOnSecondRun'].items()
                                    if pair == ['failed', 'passed']
                                    and name not in row['failedAsNamed'] and name not in row['unstable']]
        except (OSError, KeyError, ValueError, TypeError) as exc:
            row = {'lane': lane, 'part': part, 'complete': False,
                   'problems': [['verdict', f'Missing or unusable item detail ({type(exc).__name__})']],
                   'newlyUnstable': [], 'recovered': []}
        rows.append(row)
    return rows


def build_report(results, repository, run_id, publication_id, scope='broad', verdicts=None):
    if scope not in {'smoke', 'broad'}:
        raise ValueError('Unknown verification scope')
    expected = SMOKE_CHECKS if scope == 'smoke' else CHECKS
    outputs = results.get('resolve', {}).get('outputs', {})
    if (outputs.get('publication_status') == 'not-published'
            and results.get('resolve', {}).get('result') == 'success'):
        return {'failed': [], 'outcome': 'not-published',
                'marker': f'<!-- amplifier-not-published:{publication_id} -->',
                'title': 'No release published',
                'body': 'The verified publisher run skipped its publication job. No release was published '
                        'by this attempt. Installed-package smoke and broad verification were not run; '
                        'this is not a package-smoke pass.'}
    # Identity resolution and installation now share one read-only job. Keep
    # their individual outcomes in reports, including a failed/skipped install.
    if 'install_result' in outputs:
        results = {**results,
                   'resolve': {'result': outputs.get('identity_result'), 'outputs': outputs},
                   'installed-package': {'result': (outputs['install_result']
                       if outputs['install_result'] != 'success' else results['resolve'].get('result'))}}
    publication_id = str(positive_id(publication_id)) if publication_id else ''
    tag = outputs.get('tag') or (
        f'publication-run-{publication_id}' if publication_id else f'verification-run-{run_id}')
    revision = outputs.get('revision') or 'Unresolved; see identity verification failure'
    attempt = ('/attempts/' + str(positive_id(outputs['publication_run_attempt']))
               if outputs.get('publication_run_attempt') else '')
    publication = (f'[Publication run](https://github.com/{repository}/actions/runs/{publication_id}{attempt})'
                   if publication_id else 'Publication run: unverified (resolution failed)')
    failed = [name for name in expected if results.get(name, {}).get('result') != 'success']
    unstable, recovered, details = [], [], []
    for row in verdicts or []:
        if scope != 'broad' or row['lane'] not in expected:
            continue
        lane = row['lane']
        label = lane + (' ' + row['part'] if row['part'] else '')
        if (not row['complete'] or row['problems']) and lane not in failed:
            failed.append(lane)
        for name, problem in row['problems']:
            details.append(f'- {label} / `{name}`: {problem}')
        for name in row['newlyUnstable']:
            unstable.append(f'{lane} / {name}')
            details.append(f'- {label} / `{name}`: **unstable — failed, then passed**. Both original results remain evidence.')
        for name in row['recovered']:
            recovered.append(f'{lane} / {name}')
            details.append(f'- {label} / `{name}`: recovered; review and remove its stale known-failure entry.')
    outcome = 'failed' if failed else 'unstable' if unstable else 'passed'
    unstable_lanes = {name.split(' / ', 1)[0] for name in unstable}
    marker = f'<!-- amplifier-post-release{"-smoke" if scope == "smoke" else ""}:{tag} -->'
    title = f'{"Release smoke" if scope == "smoke" else "Post-release verification"}: {tag}'
    body = '\n'.join([
        marker, f'{"Release smoke" if scope == "smoke" else "Broad verification"} **{outcome}** for `{tag}`.',
        f'Release tag: `{outputs["tag"]}`.' if outputs.get('tag') else 'Release tag: unresolved.',
        f'Published revision: `{revision}`.', '',
        f'[Verification run](https://github.com/{repository}/actions/runs/{run_id}) · {publication}', '',
        *[f'- {name}: ' + ('unstable (job completed)' if name in unstable_lanes
                           and results.get(name, {}).get('result') == 'success'
                           else str(results.get(name, {}).get('result', 'missing'))) for name in expected], '',
        ('Broad suites were not run in this smoke check; their failures remain separately tracked.'
         if scope == 'smoke' else 'Full configured broad coverage was requested.'), '',
        *(['### Item outcomes', '', *details, '',
           'Original logs and first/second result artifacts are retained in the verification run linked above.', '']
          if details else []),
        'These checks run after publication. This report does not withdraw the release, '
        'move a tag, replace assets, or change installed applications.',
    ])
    return {'failed': failed, 'unstable': unstable, 'recovered': recovered, 'outcome': outcome,
            'marker': marker, 'title': title, 'body': body}


def track_report(repository, report):
    if report.get('outcome') == 'not-published':
        return
    # Read all pages so reruns update the existing per-release issue, including
    # a previously closed issue. Instability remains open without being a failed
    # lane; recovered-only debt is visible but creates no new issue.
    needs_attention = bool(report['failed'] or report.get('unstable'))
    pages = gh('api', '--paginate', '--slurp', f'repos/{repository}/issues?state=all&per_page=100')
    issue = next((row for page in pages for row in page
                  if 'pull_request' not in row and report['marker'] in (row.get('body') or '')), None)
    if issue:
        gh('api', '--method', 'PATCH', f'repos/{repository}/issues/{issue["number"]}', payload={
            'body': report['body'], 'state': 'open' if needs_attention else 'closed',
            'state_reason': 'reopened' if needs_attention else 'completed',
        })
    elif needs_attention:
        gh('api', '--method', 'POST', f'repos/{repository}/issues', payload={
            'title': report['title'], 'body': report['body'],
        })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    status = commands.add_parser('status', help='Read current or completed jobs for a specific run')
    status.add_argument('run_id', type=positive_id)
    status.add_argument('--attempt', type=positive_id, help='Default: the attempt observed at lookup')
    resolve = commands.add_parser('resolve')
    resolve.add_argument('--output', type=Path, required=True)
    download = commands.add_parser('download')
    download.add_argument('--version', required=True)
    download.add_argument('--destination', type=Path, required=True)
    report = commands.add_parser('report')
    report.add_argument('--summary-only', action='store_true',
                        help='Write the run summary without issue-write API calls')
    report.add_argument('--verdict-directory', type=Path,
                        help='Downloaded small nightly verdict artifacts from this verification run')
    args = parser.parse_args()
    if args.command == 'status':
        print(json.dumps(run_status(args.run_id, args.attempt), indent=2))
        return
    repository = os.environ['GITHUB_REPOSITORY']
    if args.command == 'resolve':
        # Freeze the actual latest published release before selecting its publisher.
        # A historical publisher rerun must not silently qualify an older release.
        latest = (newest_published_release(repository)
                  if os.environ['GITHUB_EVENT_NAME'] == 'schedule' else None)
        run = resolve_publication(repository, os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'],
                                  json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()))
        # Retain only verified publisher identity even if later artifact/tag
        # resolution fails. Never send raw dispatch input to the report.
        with args.output.open('a') as stream:
            stream.write(f'publication_run_id={run["id"]}\npublication_run_attempt={run["run_attempt"]}\n')
        if run['publication_status'] == 'not-published':
            with args.output.open('a') as stream:
                stream.write('publication_status=not-published\n')
            print(json.dumps({'publication_status': 'not-published', 'reason': 'release-job-skipped'}))
            return
        candidate = load_candidate(repository, run)
        tag = 'v' + stable_version(candidate.get('version'))
        if latest is not None and latest.get('tagName') != tag:
            raise ValueError('Latest successful publisher does not match the latest published release; '
                             'dispatch the matching publication run explicitly')
        release = gh('release', 'view', tag, '--repo', repository, '--json', RELEASE_FIELDS)
        result = resolve_candidate(candidate, release, published_revision(repository, tag))
        with args.output.open('a') as stream:
            stream.write('publication_status=published\n')
            stream.write(''.join(f'{key}={value}\n' for key, value in result.items()))
    elif args.command == 'download':
        version = stable_version(args.version)
        args.destination.mkdir(parents=True, exist_ok=False)
        subprocess.run(['gh', 'release', 'download', 'v' + version, '--repo', repository,
                        '--pattern', f'amplifier_unified-{version}-py3-none-any.whl',
                        '--pattern', f'amplifier_unified-{version}.tar.gz', '--pattern', 'SHA256SUMS',
                        '--dir', str(args.destination)], check=True)
        expected, _ = release_checksums(args.destination, version)
        common = f'amplifier-application-{version}.zip'
        revision = None
        if common in expected:
            revision = published_revision(repository, 'v' + version)
            subprocess.run(['gh', 'release', 'download', 'v' + version, '--repo', repository,
                            '--pattern', common, '--dir', str(args.destination)], check=True)
        verify_downloads(args.destination, version, revision=revision)
    else:
        results = json.loads(os.environ['RELEASE_RESULTS'])
        verdicts = (nightly_verdicts(args.verdict_directory, results.get('resolve', {}).get('outputs', {}).get('revision', ''))
                    if args.verdict_directory and os.environ.get('VERIFICATION_SCOPE', 'broad') == 'broad' else None)
        report = build_report(results, repository,
                              os.environ['GITHUB_RUN_ID'], os.environ['RELEASE_RUN_ID'],
                              os.environ.get('VERIFICATION_SCOPE', 'broad'), verdicts)
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a') as stream:
            stream.write(report['body'] + '\n')
        if not args.summary_only:
            track_report(repository, report)
        if report['failed']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
