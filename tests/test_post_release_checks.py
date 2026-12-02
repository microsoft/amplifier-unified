"""Post-publication checks bind actual release bytes and report missing proof."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest
import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('post_release_checks', ROOT / 'scripts/post_release_checks.py')
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


@pytest.mark.parametrize('attempt,path', [(None, ''), (2, '/attempts/2')])
def test_status_reads_only_the_selected_attempt_and_preserves_job_outcomes(monkeypatch, attempt, path):
    prefix = f'repos/{checks.REPOSITORY}/actions/runs/123'
    link = 'https://github.com/microsoft/amplifier-unified/actions/runs/123'
    def job(name, state, conclusion, steps):
        return {'name': name, 'status': state, 'conclusion': conclusion, 'html_url': link + '/job/1',
                'started_at': '2026-11-23T17:00:00Z',
                'completed_at': '2026-11-23T17:00:09Z' if state == 'completed' else None, 'steps': steps}
    responses = {
        ('api', prefix + path): {'name': 'Verification', 'head_sha': 'a' * 40, 'run_attempt': 2,
                                 'html_url': link, 'status': 'in_progress', 'conclusion': None},
        ('api', prefix + '/attempts/2/jobs?per_page=100&page=1'):
            {'total_count': 3, 'jobs': [job('build', 'completed', 'failure', [
                {'name': 'Install', 'status': 'completed', 'conclusion': 'success'},
                {'name': 'Test', 'status': 'completed', 'conclusion': 'failure'}])]},
        ('api', prefix + '/attempts/2/jobs?per_page=100&page=2'):
            {'total_count': 3, 'jobs': [job('browser', 'in_progress', None, [
                {'name': 'Run browser', 'status': 'in_progress', 'conclusion': None}]),
                      job('another-suite', 'completed', 'skipped', [])]},
    }
    monkeypatch.setattr(checks, 'gh', lambda *args: responses.pop(args))
    result = checks.run_status(123, attempt)
    assert not responses
    assert result['state'] == 'in_progress' and result['skippedJobs'] == 1
    assert result['url'] == link + '/attempts/2'
    assert result['jobs'] == [
        {'job': 'build', 'state': 'failure', 'url': link + '/job/1', 'seconds': 9, 'steps': ['Test']},
        {'job': 'browser', 'state': 'in_progress', 'url': link + '/job/1', 'steps': ['Run browser']},
    ]


@pytest.fixture
def publication(tmp_path, monkeypatch):
    repository = 'microsoft/amplifier-unified'
    run = {'id': 41183545409, 'run_attempt': 2, 'path': '.github/workflows/release.yml',
           'repository': {'full_name': repository}, 'head_repository': {'full_name': repository},
           'head_branch': 'main', 'head_sha': 'b' * 40, 'status': 'completed', 'conclusion': 'success'}
    exact = json.loads(json.dumps(run))
    candidate = {'version': '0.41.0', 'revision': 'a' * 40}
    release = {'tagName': 'v0.41.0', 'isDraft': False, 'isPrerelease': False, 'publishedAt': 'now'}
    upload = {'name': 'Retain selected candidate and qualified host dependency evidence',
              'status': 'completed', 'conclusion': 'success',
              'started_at': '2026-10-14T12:00:00Z', 'completed_at': '2026-10-14T12:00:10Z'}
    job = {'name': 'prepare', 'run_id': run['id'], 'run_attempt': 2, 'head_sha': run['head_sha'],
           'status': 'completed', 'conclusion': 'success', 'steps': [upload]}
    release_job = {**job, 'name': 'release', 'steps': []}
    jobs = [job, release_job]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('candidate.json', json.dumps(candidate))
        archive.writestr('resolution.json', '{}')
    data = buffer.getvalue()
    artifact = {'id': 31, 'name': 'host-source-resolution', 'expired': False,
                'created_at': '2026-10-14T12:00:05Z',
                'workflow_run': {'id': run['id'], 'head_sha': run['head_sha']},
                'digest': 'sha256:' + hashlib.sha256(data).hexdigest()}
    artifacts = [artifact]
    prefix = f'repos/{repository}/actions/runs/{run["id"]}'
    responses = {
        ('api', prefix): run,
        ('api', prefix + '/attempts/2'): exact,
        ('api', '--paginate', '--slurp', prefix + '/jobs?filter=all&per_page=100'): [{'jobs': jobs}],
        ('api', '--paginate', '--slurp', prefix + '/artifacts?per_page=100'): [{'artifacts': artifacts}],
        ('release', 'view', 'v0.41.0', '--repo', repository,
         '--json', 'tagName,isDraft,isPrerelease,publishedAt'): release,
        ('api', f'repos/{repository}/git/ref/tags/v0.41.0'): {'object': {'type': 'commit', 'sha': 'a' * 40}},
    }
    calls, downloads = [], []
    def gh(*args, **kwargs):
        calls.append(args)
        assert not kwargs
        return responses[args]
    def archive_download(command, **kwargs):
        downloads.append(command)
        assert command == ['gh', 'api', f'repos/{repository}/actions/artifacts/31/zip']
        assert not kwargs
        return data
    monkeypatch.setattr(checks, 'gh', gh)
    monkeypatch.setattr(checks.subprocess, 'check_output', archive_download)
    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'inputs': {'publication_run_id': str(run['id'])}}))
    output = tmp_path / 'outputs'
    for key, value in {'GITHUB_REPOSITORY': repository, 'GITHUB_EVENT_NAME': 'workflow_dispatch',
                       'GITHUB_REF': 'refs/heads/main', 'GITHUB_EVENT_PATH': str(event),
                       'GITHUB_SHA': 'c' * 40}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, 'argv', ['post_release_checks.py', 'resolve', '--output', str(output)])
    return {'run': run, 'exact': exact, 'job': job, 'release_job': release_job,
            'jobs': jobs, 'upload': upload, 'artifact': artifact,
            'artifacts': artifacts, 'release': release, 'responses': responses,
            'calls': calls, 'downloads': downloads, 'event': event, 'output': output, 'prefix': prefix}


@pytest.mark.parametrize('value', ['', '0', '-1', '1.5', '1e2', ' 12', '12\n', '１２', True, None,
                                  '41183545409; echo unsafe', '../41183545409'])
def test_manual_run_id_rejected_before_any_api_or_download(publication, value):
    publication['event'].write_text(json.dumps({'inputs': {'publication_run_id': value}}))
    with pytest.raises(ValueError, match='positive integer'):
        checks.main()
    assert publication['calls'] == publication['downloads'] == []
    assert not publication['output'].exists()


@pytest.mark.parametrize(('key', 'value'), [
    ('GITHUB_REF', 'refs/heads/repair'), ('GITHUB_REF', 'refs/tags/v0.41.0'),
    ('GITHUB_REPOSITORY', 'fork/amplifier-unified'), ('GITHUB_EVENT_NAME', 'push'),
])
def test_manual_context_rejected_before_api(publication, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        checks.main()
    assert publication['calls'] == publication['downloads'] == []
    assert not publication['output'].exists()


@pytest.mark.parametrize('source', ['run', 'exact'])
@pytest.mark.parametrize(('field', 'value'), [
    ('id', 41183545410), ('id', '41183545409'), ('id', 41183545409.0),
    ('repository', {'full_name': 'other/repo'}),
    ('head_repository', {'full_name': 'fork/amplifier-unified'}), ('head_repository', None),
    ('head_branch', 'repair'), ('path', '.github/workflows/python-checks.yml'),
    ('status', 'in_progress'), ('conclusion', 'failure'), ('conclusion', 'cancelled'),
    ('conclusion', None), ('run_attempt', None), ('run_attempt', 0), ('run_attempt', True),
    ('run_attempt', '2'), ('run_attempt', 2.0), ('head_sha', 'main'),
])
def test_manual_publisher_mismatch_stops_before_artifacts(publication, source, field, value):
    publication[source][field] = value
    with pytest.raises(ValueError):
        checks.main()
    assert all(args[0] == 'api' and args[-1] in (
        publication['prefix'], publication['prefix'] + '/attempts/2') for args in publication['calls'])
    assert publication['downloads'] == []
    assert not publication['output'].exists()


@pytest.mark.parametrize(('field', 'value'), [('run_attempt', 3), ('head_sha', 'd' * 40)])
def test_attempt_lookup_cannot_silently_change_identity(publication, field, value):
    publication['exact'][field] = value
    with pytest.raises(ValueError):
        checks.main()
    assert len(publication['calls']) == 2
    assert publication['downloads'] == []
    assert not publication['output'].exists()


@pytest.mark.parametrize('event_name', ['workflow_dispatch', 'workflow_run'])
@pytest.mark.parametrize('prepare_attempt', [1, 2])
@pytest.mark.parametrize('release_attempt', [1, 2])
def test_both_routes_resolve_exact_attempt_then_published_candidate(
    publication, monkeypatch, event_name, prepare_attempt, release_attempt,
):
    # Publication attempt 2 can reuse prepare from attempt 1 after rerunning only
    # failed jobs. Its successful publication identity still stays at attempt 2.
    publication['job']['run_attempt'] = prepare_attempt
    publication['release_job']['run_attempt'] = release_attempt
    if event_name == 'workflow_run':
        publication['event'].write_text(json.dumps({'workflow_run': publication['exact']}))
        monkeypatch.setenv('GITHUB_EVENT_NAME', event_name)
        # A newer attempt must not replace the completed triggering attempt.
        publication['run'].update(run_attempt=3, status='in_progress', conclusion=None)
    checks.main()
    assert publication['output'].read_text().splitlines() == [
        'publication_run_id=41183545409', 'publication_run_attempt=2',
        'publication_status=published',
        'version=0.41.0', 'tag=v0.41.0', 'revision=' + 'a' * 40]
    assert len(publication['downloads']) == 1
    assert ('api', publication['prefix'] + '/attempts/2') in publication['calls']
    assert ('api', '--paginate', '--slurp',
            publication['prefix'] + '/jobs?filter=all&per_page=100') in publication['calls']
    assert (('api', publication['prefix']) in publication['calls']) == (event_name == 'workflow_dispatch')
    assert publication['calls'][-1][-1].endswith('/git/ref/tags/v0.41.0')


@pytest.mark.parametrize('event_name', ['workflow_dispatch', 'workflow_run'])
def test_successful_prepare_only_run_stops_before_candidate_or_release_lookup(
    publication, monkeypatch, event_name,
):
    publication['release_job']['conclusion'] = 'skipped'
    if event_name == 'workflow_run':
        publication['event'].write_text(json.dumps({'workflow_run': publication['exact']}))
        monkeypatch.setenv('GITHUB_EVENT_NAME', event_name)
    checks.main()
    assert publication['output'].read_text().splitlines() == [
        'publication_run_id=41183545409', 'publication_run_attempt=2',
        'publication_status=not-published']
    assert publication['downloads'] == []
    assert all(call[0] == 'api' and '/artifacts' not in call[-1]
               and '/git/ref/' not in call[-1] for call in publication['calls'])


@pytest.mark.parametrize('event_name', ['workflow_dispatch', 'workflow_run'])
@pytest.mark.parametrize('conclusion', ['success', 'skipped'])
def test_completed_publisher_uses_release_outcome_despite_stale_job_progress(
    publication, monkeypatch, event_name, conclusion,
):
    # Success reproduces the 0.141.20 job shape from every jobs/check-run
    # endpoint. A skipped outcome must still mean no publication.
    publication['release_job'].update(
        status='in_progress', conclusion=conclusion,
        started_at='2026-12-02T18:20:41Z', completed_at='2026-12-02T18:21:18Z',
    )
    if event_name == 'workflow_run':
        publication['event'].write_text(json.dumps({'workflow_run': publication['exact']}))
        monkeypatch.setenv('GITHUB_EVENT_NAME', event_name)
    checks.main()
    expected = 'published' if conclusion == 'success' else 'not-published'
    assert f'publication_status={expected}\n' in publication['output'].read_text()
    assert len(publication['downloads']) == (1 if conclusion == 'success' else 0)


@pytest.mark.parametrize('mutation', [
    'missing', 'failed', 'cancelled', 'in-progress', 'duplicate', 'duplicate-failed',
    'other-run', 'other-head', 'unknown-attempt', 'zero-attempt', 'text-attempt',
    'bool-attempt', 'future-only', 'missing-conclusion', 'unknown-conclusion',
    'timed-out', 'neutral', 'action-required',
])
def test_release_job_must_be_unambiguous_and_bound_before_artifacts(publication, mutation):
    latest = publication['release_job']
    if mutation == 'missing':
        publication['jobs'].remove(latest)
    elif mutation in ('failed', 'cancelled'):
        latest['conclusion'] = 'failure' if mutation == 'failed' else mutation
    elif mutation == 'in-progress':
        latest.update(status='in_progress', conclusion=None)
    elif mutation in ('missing-conclusion', 'unknown-conclusion', 'timed-out', 'neutral', 'action-required'):
        latest['conclusion'] = {'missing-conclusion': None, 'unknown-conclusion': 'unknown',
                                'timed-out': 'timed_out', 'neutral': 'neutral',
                                'action-required': 'action_required'}[mutation]
    elif mutation.startswith('duplicate'):
        publication['jobs'].append({**latest, 'conclusion': (
            'failure' if mutation == 'duplicate-failed' else 'success')})
    elif mutation == 'other-run':
        latest['run_id'] += 1
    elif mutation == 'other-head':
        latest['head_sha'] = 'd' * 40
    else:
        latest['run_attempt'] = {'unknown-attempt': None, 'zero-attempt': 0,
                                 'text-attempt': '2', 'bool-attempt': True,
                                 'future-only': 3}[mutation]
    with pytest.raises(ValueError):
        checks.main()
    assert publication['downloads'] == []
    assert all(call[0] == 'api' and '/artifacts' not in call[-1]
               and '/git/ref/' not in call[-1] for call in publication['calls'])
    assert not publication['output'].exists()


@pytest.mark.parametrize('conclusion', ['failure', 'skipped'])
def test_latest_release_outcome_never_falls_back_to_older_success(publication, conclusion):
    older = {**publication['release_job'], 'run_attempt': 1}
    publication['jobs'].insert(0, older)
    publication['release_job']['conclusion'] = conclusion
    if conclusion == 'failure':
        with pytest.raises(ValueError):
            checks.main()
    else:
        checks.main()
        assert 'publication_status=not-published\n' in publication['output'].read_text()
    assert publication['downloads'] == []
    assert not any('/artifacts' in call[-1] or call[0] == 'release' for call in publication['calls'])


def test_release_job_selection_ignores_later_attempts_across_all_job_pages(publication):
    older = {**publication['release_job'], 'run_attempt': 1, 'conclusion': 'failure'}
    future = {**publication['release_job'], 'run_attempt': 3, 'conclusion': 'skipped'}
    publication['responses'][('api', '--paginate', '--slurp',
                              publication['prefix'] + '/jobs?filter=all&per_page=100')] = [
        {'jobs': [future]}, {'jobs': [publication['job'], publication['release_job']]},
        {'jobs': [older]}]
    checks.main()
    assert 'publication_status=published\n' in publication['output'].read_text()
    assert len(publication['downloads']) == 1


@pytest.mark.parametrize('mutation', [
    'future-job-attempt', 'job-run', 'job-head', 'job-failed', 'upload-failed', 'no-upload', 'unknown-time',
    'old-artifact', 'new-artifact', 'ambiguous', 'expired', 'artifact-run', 'artifact-head',
])
def test_candidate_download_requires_exact_attempt_upload(publication, mutation):
    if mutation == 'future-job-attempt':
        publication['job']['run_attempt'] = 3
    elif mutation == 'job-run':
        publication['job']['run_id'] += 1
    elif mutation == 'job-head':
        publication['job']['head_sha'] = 'd' * 40
    elif mutation == 'job-failed':
        publication['job']['conclusion'] = 'failure'
    elif mutation == 'upload-failed':
        publication['upload']['conclusion'] = 'failure'
    elif mutation == 'no-upload':
        publication['job']['steps'] = []
    elif mutation == 'unknown-time':
        publication['upload']['started_at'] = '2026-10-14T12:00:00'
    elif mutation in ('old-artifact', 'new-artifact'):
        publication['artifact']['created_at'] = (
            '2026-10-13T12:00:05Z' if mutation == 'old-artifact' else '2026-10-15T12:00:05Z')
    elif mutation == 'ambiguous':
        publication['artifacts'].append({**publication['artifact'], 'id': 32})
    elif mutation == 'expired':
        publication['artifact']['expired'] = True
    elif mutation == 'artifact-run':
        publication['artifact']['workflow_run']['id'] += 1
    else:
        publication['artifact']['workflow_run']['head_sha'] = 'd' * 40
    with pytest.raises(ValueError):
        checks.main()
    assert publication['downloads'] == []
    assert not any(args[0] == 'release' for args in publication['calls'])
    assert publication['output'].read_text() == 'publication_run_id=41183545409\npublication_run_attempt=2\n'


@pytest.mark.parametrize('mutation', [
    'failed', 'cancelled', 'skipped', 'in-progress', 'ambiguous', 'ambiguous-failed',
    'no-upload', 'failed-upload', 'other-run', 'other-head',
])
def test_latest_prepare_cannot_fall_back_to_earlier_success(publication, mutation):
    older = json.loads(json.dumps(publication['job']))
    older['run_attempt'] = 1
    publication['jobs'].insert(0, older)
    latest = publication['job']
    if mutation in ('failed', 'cancelled', 'skipped'):
        latest['conclusion'] = 'failure' if mutation == 'failed' else mutation
    elif mutation == 'in-progress':
        latest.update(status='in_progress', conclusion=None)
    elif mutation in ('ambiguous', 'ambiguous-failed'):
        publication['jobs'].append({**latest, 'conclusion': (
            'failure' if mutation == 'ambiguous-failed' else 'success')})
    elif mutation == 'no-upload':
        latest['steps'] = []
    elif mutation == 'failed-upload':
        publication['upload']['conclusion'] = 'failure'
    elif mutation == 'other-run':
        latest['run_id'] += 1
    else:
        latest['head_sha'] = 'd' * 40
    with pytest.raises(ValueError):
        checks.main()
    assert publication['downloads'] == []
    assert not any(args[0] == 'release' for args in publication['calls'])
    assert publication['output'].read_text() == 'publication_run_id=41183545409\npublication_run_attempt=2\n'


@pytest.mark.parametrize('attempt', [None, 0, -1, True, '1', 1.0, 3])
def test_missing_or_unknown_earlier_prepare_does_not_download(publication, attempt):
    if attempt is None:
        publication['jobs'].clear()
    else:
        publication['job']['run_attempt'] = attempt
    with pytest.raises(ValueError):
        checks.main()
    assert publication['downloads'] == []
    assert not any(args[0] == 'release' for args in publication['calls'])


def test_all_job_pages_select_latest_applicable_prepare_not_future(publication):
    older = json.loads(json.dumps(publication['job']))
    older.update(run_attempt=1, conclusion='failure')
    future = json.loads(json.dumps(publication['job']))
    future['run_attempt'] = 3
    future['steps'][0].update(started_at='2026-10-15T12:00:00Z', completed_at='2026-10-15T12:00:10Z')
    # Deliberately reverse chronological order across pages. Neither first,
    # last, nor latest successful overall is a safe selection.
    publication['responses'][('api', '--paginate', '--slurp',
                              publication['prefix'] + '/jobs?filter=all&per_page=100')] = [
        {'jobs': [future]}, {'jobs': [publication['job'], publication['release_job']]},
        {'jobs': [older]}]
    publication['artifacts'].append({**publication['artifact'], 'id': 32,
                                    'created_at': '2026-10-15T12:00:05Z'})
    checks.main()
    assert len(publication['downloads']) == 1
    assert publication['downloads'][0][-1].endswith('/artifacts/31/zip')
    assert 'publication_run_attempt=2\n' in publication['output'].read_text()


def test_run_wide_artifacts_cannot_substitute_another_attempt(publication):
    publication['artifacts'].insert(0, {**publication['artifact'], 'id': 30,
                                      'created_at': '2026-10-13T12:00:05Z'})
    publication['artifacts'].append({**publication['artifact'], 'id': 32,
                                    'created_at': '2026-10-15T12:00:05Z'})
    checks.main()
    assert publication['downloads'][0][-1].endswith('/artifacts/31/zip')


def test_changed_candidate_archive_does_not_reach_release_lookup(publication):
    publication['artifact']['digest'] = 'sha256:' + '0' * 64
    with pytest.raises(ValueError, match='digest'):
        checks.main()
    assert len(publication['downloads']) == 1
    assert not any(args[0] == 'release' for args in publication['calls'])
    assert 'tag=' not in publication['output'].read_text()


def test_manual_resolution_still_requires_matching_published_tag(publication):
    publication['responses'][('api', 'repos/microsoft/amplifier-unified/git/ref/tags/v0.41.0')][
        'object']['sha'] = 'b' * 40
    with pytest.raises(ValueError, match='differs'):
        checks.main()
    assert publication['output'].read_text() == 'publication_run_id=41183545409\npublication_run_attempt=2\n'


def test_published_identity_uses_candidate_not_later_workflow_head():
    candidate = {'version': '1.2.3', 'revision': 'a' * 40}
    release = {'tagName': 'v1.2.3', 'isDraft': False, 'isPrerelease': False, 'publishedAt': 'now'}
    assert checks.resolve_candidate(candidate, release, 'a' * 40)['revision'] == 'a' * 40
    with pytest.raises(ValueError, match='differs'):
        checks.resolve_candidate(candidate, release, 'b' * 40)
    for key, value in [('isDraft', True), ('isPrerelease', True), ('publishedAt', None), ('tagName', 'v1.2.4')]:
        with pytest.raises(ValueError, match='published stable'):
            checks.resolve_candidate(candidate, {**release, key: value}, 'a' * 40)


@pytest.mark.parametrize('version', ['main', '../1.2.3', '1.2.3\nrevision=main', '1.2.3-rc1', None])
def test_invalid_release_identifiers_are_rejected(version):
    with pytest.raises(ValueError):
        checks.stable_version(version)


@pytest.mark.parametrize('mutation', ['none', 'bytes', 'missing', 'duplicate', 'path'])
def test_both_published_distributions_must_match_checksums(tmp_path, mutation):
    names = ['amplifier_unified-1.2.3-py3-none-any.whl', 'amplifier_unified-1.2.3.tar.gz']
    lines = []
    for name in names:
        (tmp_path / name).write_bytes(name.encode())
        lines.append(hashlib.sha256(name.encode()).hexdigest() + '  ' + name)
    if mutation == 'bytes':
        (tmp_path / names[0]).write_bytes(b'changed')
    elif mutation == 'missing':
        lines.pop()
    elif mutation == 'duplicate':
        lines.append(lines[0])
    elif mutation == 'path':
        lines[0] = lines[0].replace(names[0], '../' + names[0])
    (tmp_path / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
    if mutation == 'none':
        assert checks.verify_downloads(tmp_path, '1.2.3')['verified']
    else:
        with pytest.raises(ValueError):
            checks.verify_downloads(tmp_path, '1.2.3')
        assert not (tmp_path / 'verification.json').exists()


@pytest.fixture
def downloaded_distributions(tmp_path):
    entries = {}
    for name in ('amplifier_unified-1.2.3-py3-none-any.whl', 'amplifier_unified-1.2.3.tar.gz'):
        (tmp_path / name).write_bytes(name.encode())
        entries[name] = hashlib.sha256(name.encode()).hexdigest()
    return entries


def native_checksums(target='darwin-aarch64', *, signed=True):
    names = ['complete-hosts.json']
    names.extend(f'amplifier-unified-1.2.3-{target}.{suffix}'
                 for suffix in ('zip', 'manifest.json'))
    if signed:
        names.extend(f'amplifier-unified-1.2.3-{target}.{suffix}'
                     for suffix in ('signing.json', 'notary.json'))
    return {name: hashlib.sha256(name.encode()).hexdigest() for name in names}


@pytest.mark.parametrize('target,signed', [
    ('darwin-aarch64', True), ('darwin-x86_64', True), ('darwin-aarch64', False),
    ('linux-aarch64', False), ('linux-x86_64', False),
    ('windows-aarch64', False), ('windows-x86_64', False),
])
def test_native_checksum_entries_do_not_claim_native_bytes_were_verified(
    tmp_path, downloaded_distributions, target, signed,
):
    extras = native_checksums(target, signed=signed)
    entries = {**downloaded_distributions, **extras}
    (tmp_path / 'SHA256SUMS').write_text(''.join(f'{sha}  {name}\n' for name, sha in entries.items()))
    # The installed-package download intentionally contains no native artifacts.
    assert all(not (tmp_path / name).exists() for name in extras)
    report = checks.verify_downloads(tmp_path, '1.2.3')
    assert report['verified'] is True
    assert report['assets'] == downloaded_distributions
    assert report['additionalChecksums'] == extras
    assert report['scope'] == 'python-distributions'
    assert report['nativeBytesVerified'] is False
    assert json.loads((tmp_path / 'verification.json').read_text()) == report


@pytest.mark.parametrize('mutation', [
    'digest', 'uppercase-digest', 'duplicate', 'path', 'absolute-path', 'backslash',
    'wrong-version', 'unknown-name', 'unknown-target', 'extra-field', 'blank-line',
    'no-zip', 'no-manifest', 'no-receipt', 'orphan-receipt', 'no-signing', 'no-notary',
    'non-darwin-signing',
])
def test_native_checksum_allowance_still_rejects_malformed_or_unpaired_entries(
    tmp_path, downloaded_distributions, mutation,
):
    extras = native_checksums()
    zip_name = 'amplifier-unified-1.2.3-darwin-aarch64.zip'
    if mutation in ('no-zip', 'no-manifest', 'no-signing', 'no-notary'):
        suffix = {'no-zip': 'zip', 'no-manifest': 'manifest.json',
                  'no-signing': 'signing.json', 'no-notary': 'notary.json'}[mutation]
        del extras[f'amplifier-unified-1.2.3-darwin-aarch64.{suffix}']
    elif mutation == 'no-receipt':
        del extras['complete-hosts.json']
    elif mutation == 'orphan-receipt':
        extras = {'complete-hosts.json': extras['complete-hosts.json']}
    elif mutation == 'non-darwin-signing':
        extras = native_checksums('linux-aarch64')
    elif mutation in ('digest', 'uppercase-digest'):
        extras[zip_name] = 'bad' if mutation == 'digest' else 'A' * 64
    elif mutation in ('path', 'absolute-path', 'backslash', 'wrong-version',
                      'unknown-name', 'unknown-target'):
        name = {'path': '../' + zip_name, 'absolute-path': '/' + zip_name,
                'backslash': 'folder\\' + zip_name,
                'wrong-version': zip_name.replace('1.2.3', '1.2.4'),
                'unknown-name': 'arbitrary.zip',
                'unknown-target': zip_name.replace('aarch64', 'arm64')}[mutation]
        extras[name] = extras.pop(zip_name)
    entries = {**downloaded_distributions, **extras}
    lines = [f'{sha}  {name}' for name, sha in entries.items()]
    if mutation == 'duplicate':
        lines.append(lines[-1])
    elif mutation == 'extra-field':
        lines[-1] += ' unexpected'
    elif mutation == 'blank-line':
        lines.insert(1, '')
    (tmp_path / 'SHA256SUMS').write_text('\n'.join(lines) + '\n')
    with pytest.raises(ValueError):
        checks.verify_downloads(tmp_path, '1.2.3')
    assert not (tmp_path / 'verification.json').exists()


def test_native_checksums_cannot_hide_changed_python_distribution(tmp_path, downloaded_distributions):
    entries = {**downloaded_distributions, **native_checksums()}
    (tmp_path / 'SHA256SUMS').write_text(''.join(f'{sha}  {name}\n' for name, sha in entries.items()))
    (tmp_path / 'amplifier_unified-1.2.3-py3-none-any.whl').write_bytes(b'changed wheel')
    with pytest.raises(ValueError, match='checksum mismatch'):
        checks.verify_downloads(tmp_path, '1.2.3')
    assert not (tmp_path / 'verification.json').exists()


@pytest.mark.parametrize('incomplete_second_target', [False, True])
def test_native_checksum_groups_each_need_their_own_payload_pair(
    tmp_path, downloaded_distributions, incomplete_second_target,
):
    extras = {**native_checksums('darwin-aarch64'), **native_checksums('darwin-x86_64')}
    if incomplete_second_target:
        del extras['amplifier-unified-1.2.3-darwin-x86_64.manifest.json']
    entries = {**downloaded_distributions, **extras}
    (tmp_path / 'SHA256SUMS').write_text(''.join(f'{sha}  {name}\n' for name, sha in entries.items()))
    if incomplete_second_target:
        with pytest.raises(ValueError):
            checks.verify_downloads(tmp_path, '1.2.3')
        assert not (tmp_path / 'verification.json').exists()
    else:
        assert checks.verify_downloads(tmp_path, '1.2.3')['additionalChecksums'] == extras


def test_release_checksum_manifest_is_bounded_before_parsing(tmp_path, downloaded_distributions):
    (tmp_path / 'SHA256SUMS').write_bytes(b' ' * (64 * 1024 + 1))
    with pytest.raises(ValueError):
        checks.verify_downloads(tmp_path, '1.2.3')
    assert not (tmp_path / 'verification.json').exists()


@pytest.fixture
def common_distributions(tmp_path):
    from test_consumer_composition import application
    archive, _ = application(tmp_path, version='1.2.3')
    common = tmp_path / 'amplifier-application-1.2.3.zip'
    archive.rename(common)
    wheel = tmp_path / 'amplifier_unified-1.2.3-py3-none-any.whl'
    source = tmp_path / 'amplifier_unified-1.2.3.tar.gz'
    source.write_bytes(b'original source archive fixture')
    return {'wheel': wheel, 'source': source, 'common': common}


@pytest.mark.parametrize('mutation', [
    'none', 'missing', 'checksum', 'wheel', 'member', 'revision', 'no-revision', 'wrong-version',
])
def test_common_application_is_verified_against_original_wheel_and_release_source(
    tmp_path, common_distributions, mutation,
):
    paths = common_distributions
    common = paths['common']
    if mutation == 'wheel':
        # Even checksums matching both downloads cannot excuse a different wheel.
        with zipfile.ZipFile(paths['wheel'], 'a') as archive:
            archive.writestr('another-file.py', 'different wheel')
    elif mutation == 'member':
        with zipfile.ZipFile(common) as archive:
            files = {row.filename: (row, archive.read(row.filename)) for row in archive.infolist()}
        row, _ = files['amplifier_web/cli.py']
        files[row.filename] = row, b'changed application source\n'
        with zipfile.ZipFile(common, 'w') as archive:
            for row, raw in files.values():
                archive.writestr(row, raw)
    elif mutation == 'wrong-version':
        paths['common'] = common.rename(tmp_path / 'amplifier-application-1.2.4.zip')
    entries = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths.values()}
    (tmp_path / 'SHA256SUMS').write_text(''.join(f'{digest}  {name}\n' for name, digest in entries.items()))
    if mutation == 'checksum':
        common.write_bytes(common.read_bytes() + b'changed after checksums')
    elif mutation == 'missing':
        common.unlink()
    revision = None if mutation == 'no-revision' else ('b' if mutation == 'revision' else 'a') * 40
    if mutation == 'none':
        report = checks.verify_downloads(tmp_path, '1.2.3', revision=revision)
        assert report['assets'] == entries and report['additionalChecksums'] == {}
        assert report['revision'] == revision and report['scope'] == 'application-artifacts'
        assert report['commonApplicationVerified'] is True and report['nativeBytesVerified'] is False
    else:
        with pytest.raises(ValueError):
            checks.verify_downloads(tmp_path, '1.2.3', revision=revision)
        assert not (tmp_path / 'verification.json').exists()


@pytest.mark.parametrize('common', [False, True])
def test_download_fetches_only_the_exact_declared_common_application(
    tmp_path, common_distributions, monkeypatch, common,
):
    paths = {p.name: p.read_bytes() for key, p in common_distributions.items() if common or key != 'common'}
    sums = ''.join(f'{hashlib.sha256(raw).hexdigest()}  {name}\n' for name, raw in paths.items()).encode()
    downloads, revisions = [], []
    destination = tmp_path / 'download'
    monkeypatch.setenv('GITHUB_REPOSITORY', checks.REPOSITORY)
    monkeypatch.setattr(sys, 'argv', ['post_release_checks.py', 'download', '--version', '1.2.3',
                                    '--destination', str(destination)])

    def download(command, *, check):
        assert check is True and command[:4] == ['gh', 'release', 'download', 'v1.2.3']
        assert command[4:6] == ['--repo', checks.REPOSITORY]
        assert command[-2:] == ['--dir', str(destination)]
        names = [command[i + 1] for i, part in enumerate(command) if part == '--pattern']
        downloads.append(names)
        for name in names:
            (destination / name).write_bytes(sums if name == 'SHA256SUMS' else paths[name])

    def revision(repository, tag):
        revisions.append((repository, tag))
        return 'a' * 40

    monkeypatch.setattr(checks.subprocess, 'run', download)
    monkeypatch.setattr(checks, 'published_revision', revision)
    checks.main()
    assert downloads == [[
        'amplifier_unified-1.2.3-py3-none-any.whl', 'amplifier_unified-1.2.3.tar.gz', 'SHA256SUMS',
    ]] + ([['amplifier-application-1.2.3.zip']] if common else [])
    assert revisions == ([(checks.REPOSITORY, 'v1.2.3')] if common else [])
    report = json.loads((destination / 'verification.json').read_text())
    assert report['commonApplicationVerified'] is common and set(report['assets']) == set(paths)


def results():
    return {name: {'result': 'success'} for name in checks.CHECKS}


@pytest.mark.parametrize('outcome', ['failure', 'cancelled', 'skipped', None])
def test_missing_or_failed_checks_are_not_reported_as_success(outcome):
    value = results()
    if outcome is None:
        value.pop('browser')
    else:
        value['browser']['result'] = outcome
    report = checks.build_report(value, 'owner/app', '12', '11')
    assert report['failed'] == ['browser']
    assert 'publication-run-11' in report['title']
    assert 'actions/runs/12' in report['body']


def test_resolver_failure_report_does_not_invent_release_or_publication():
    value = {name: {'result': 'skipped'} for name in checks.CHECKS}
    value['resolve']['result'] = 'failure'
    report = checks.build_report(value, 'owner/app', '12', '')
    assert report['title'] == 'Post-release verification: verification-run-12'
    assert report['failed'] == list(checks.CHECKS)
    assert 'Release tag: unresolved.' in report['body']
    assert 'Publication run: unverified' in report['body']
    assert '[Publication run](' not in report['body']
    assert 'actions/runs/12' in report['body']


def test_manual_report_reads_only_verified_resolver_output(monkeypatch, tmp_path):
    value = results()
    value['resolve']['outputs'] = {'tag': 'v0.41.0', 'revision': 'a' * 40,
                                 'publication_run_id': '41183545409', 'publication_run_attempt': '2'}
    for key, content in {'GITHUB_REPOSITORY': 'owner/app', 'GITHUB_RUN_ID': '12',
                         'RELEASE_RUN_ID': '41183545409', 'RELEASE_RESULTS': json.dumps(value),
                         'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary')}.items():
        monkeypatch.setenv(key, content)
    monkeypatch.setattr(sys, 'argv', ['post_release_checks.py', 'report'])
    reports = []
    monkeypatch.setattr(checks, 'track_report', lambda repository, report: reports.append(report))
    checks.main()
    assert len(reports) == 1 and reports[0]['failed'] == []
    assert 'actions/runs/41183545409/attempts/2)' in reports[0]['body']
    assert (tmp_path / 'summary').read_text() == reports[0]['body'] + '\n'


@pytest.mark.parametrize('failed,existing', [(False, False), (True, False), (True, True), (False, True)])
def test_failure_tracking_is_per_release_and_recovery_closes_it(monkeypatch, failed, existing):
    value = results()
    value['resolve']['outputs'] = {'tag': 'v1.2.3', 'revision': 'a' * 40}
    if failed:
        value['readiness']['result'] = 'failure'
    report = checks.build_report(value, 'owner/app', '12', '11')
    calls = []
    def gh(*args, payload=None):
        calls.append((args, payload))
        if '--paginate' in args:
            return [[{'number': 10, 'body': report['marker']}] if existing else []]
        return {}
    monkeypatch.setattr(checks, 'gh', gh)
    checks.track_report('owner/app', report)
    writes = [(args, payload) for args, payload in calls if payload is not None]
    if not failed and not existing:
        assert writes == []
    elif existing:
        assert len(writes) == 1 and 'PATCH' in writes[0][0]
        assert writes[0][1]['state'] == ('open' if failed else 'closed')
    else:
        assert len(writes) == 1 and 'POST' in writes[0][0]
        assert writes[0][1]['title'] == 'Post-release verification: v1.2.3'


def nightly_detail(lane='browser', part='1/4', **changes):
    return {'schemaVersion': 1, 'lane': lane, 'part': part, 'complete': True, 'problems': [],
            'failedAsNamed': [], 'unstable': {}, 'changedOnSecondRun': {}, 'newlyUnstable': [],
            'recovered': [], **changes}


@pytest.mark.parametrize('existing', [False, True])
def test_unstable_broad_outcome_tracks_same_issue_without_failing_lane(monkeypatch, existing):
    row = nightly_detail(newlyUnstable=['varies'], recovered=['repaired'])
    report = checks.build_report(results(), 'owner/app', '12', '11', verdicts=[row])
    assert report['outcome'] == 'unstable' and report['failed'] == []
    assert report['unstable'] == ['browser / varies']
    assert '**unstable**' in report['body'] and '**passed**' not in report['body']
    assert 'failed, then passed' in report['body'] and 'repaired' in report['body']
    assert 'actions/runs/12' in report['body']
    calls = []
    def gh(*args, payload=None):
        calls.append((args, payload))
        return [[{'number': 10, 'body': report['marker']}] if existing else []] if payload is None else {}
    monkeypatch.setattr(checks, 'gh', gh)
    checks.track_report('owner/app', report)
    writes = [(args, payload) for args, payload in calls if payload is not None]
    assert len(writes) == 1
    if existing:
        assert 'PATCH' in writes[0][0] and writes[0][1]['state'] == 'open'
    else:
        assert 'POST' in writes[0][0] and writes[0][1]['title'] == report['title']


def test_recovered_detail_is_visible_but_does_not_create_an_issue(monkeypatch):
    report = checks.build_report(results(), 'owner/app', '12', '11',
                                 verdicts=[nightly_detail(recovered=['repaired'])])
    assert report['outcome'] == 'passed' and report['recovered'] == ['browser / repaired']
    calls = []
    monkeypatch.setattr(checks, 'gh', lambda *a, **kw: calls.append((a, kw)) or [[]])
    checks.track_report('owner/app', report)
    assert len(calls) == 1 and not calls[0][1]
    smoke = checks.build_report(results(), 'owner/app', '12', '11', scope='smoke',
                                 verdicts=[nightly_detail(newlyUnstable=['varies'])])
    assert smoke['unstable'] == [] and 'varies' not in smoke['body']


def test_real_job_or_item_error_remains_failed_despite_unstable_diagnosis():
    value = results()
    value['browser']['result'] = 'failure'
    report = checks.build_report(value, 'owner/app', '12', '11',
                                 verdicts=[nightly_detail(newlyUnstable=['varies'])])
    assert report['outcome'] == 'failed' and report['failed'] == ['browser']
    report = checks.build_report(results(), 'owner/app', '12', '11', verdicts=[
        nightly_detail(problems=[['timeout', 'no result (timeout)']], newlyUnstable=['varies'])])
    assert report['outcome'] == 'failed' and report['failed'] == ['browser']
    assert 'no result (timeout)' in report['body']


def test_small_verdict_reader_keeps_latest_attempt_and_all_unrerun_parts(tmp_path):
    revision = 'a' * 40
    def save(lane, part, attempt, **changes):
        suffix = '' if part is None else '-' + part.split('/')[0]
        directory = tmp_path / f'nightly-verdict-{lane}{suffix}-{revision}-{attempt}'
        directory.mkdir()
        path = directory / 'verdict.json'
        path.write_text(json.dumps(nightly_detail(lane, part, **changes)))
        return path
    save('readiness', None, 1)
    for n in range(1, 5):
        save('browser', f'{n}/4', 1)
    for n in range(1, 7):
        save('python', f'{n}/6', 1)
    latest = save('browser', '1/4', 2, changedOnSecondRun={'varies': ['failed', 'passed']},
                  recovered=['repaired'])
    # Other releases and unrelated artifacts never supply this release's result.
    other = tmp_path / f'nightly-verdict-browser-1-{"b" * 40}-9'
    other.mkdir()
    (other / 'verdict.json').write_text('not JSON')
    rows = checks.nightly_verdicts(tmp_path, revision)
    assert len(rows) == 11 and all(row['complete'] for row in rows)
    report = checks.build_report(results(), 'owner/app', '12', '11', verdicts=rows)
    assert report['outcome'] == 'unstable' and report['unstable'] == ['browser / varies']
    assert report['recovered'] == ['browser / repaired']
    latest.write_text('not JSON')
    report = checks.build_report(results(), 'owner/app', '12', '11',
                                 verdicts=checks.nightly_verdicts(tmp_path, revision))
    assert report['failed'] == ['browser'] and 'Missing or unusable item detail' in report['body']


def test_absent_verdicts_are_visible_and_never_clean_item_acceptance(tmp_path):
    report = checks.build_report(results(), 'owner/app', '12', '11',
                                 verdicts=checks.nightly_verdicts(tmp_path, 'a' * 40))
    assert report['outcome'] == 'failed'
    assert set(report['failed']) == {'readiness', 'browser', 'python'}
    assert report['body'].count('Missing or unusable item detail') == 11


@pytest.mark.parametrize('change', [
    {'part': '2/4'}, {'lane': 'python'}, {'problems': ['truncated']},
    {'recovered': [None]}, {'changedOnSecondRun': {'case': 'passed'}},
])
def test_inconsistent_or_malformed_verdict_detail_stays_visible(tmp_path, change):
    folder = tmp_path / f'nightly-verdict-browser-1-{"a" * 40}-1'
    folder.mkdir()
    (folder / 'verdict.json').write_text(json.dumps(nightly_detail(**change)))
    row = next(row for row in checks.nightly_verdicts(tmp_path, 'a' * 40)
               if row['lane'] == 'browser' and row['part'] == '1/4')
    assert not row['complete'] and row['problems'][0][0] == 'verdict'


def test_small_verdict_uploads_preserve_each_lane_part_and_selected_revision():
    for workflow_name, job_name, lane, count, path in [
        ('public-readiness.yml', 'critical', 'readiness', None, 'output/readiness-checks/verdict.json'),
        ('browser-checks.yml', 'browser', 'browser', 4, 'output/browser-checks/verdict.json'),
        ('python-checks.yml', 'python', 'python', 6, 'output/python-checks/verdict.json'),
    ]:
        workflow = yaml.load((ROOT / '.github/workflows' / workflow_name).read_text(), Loader=yaml.BaseLoader)
        step, = [row for row in workflow['jobs'][job_name]['steps']
                 if row.get('name') == 'Retain small nightly verdict for the release report']
        part = '-${{ matrix.part }}' if count else ''
        assert step['with']['name'] == ('nightly-verdict-' + lane + part
            + '-${{ inputs.revision || github.sha }}-${{ github.run_attempt }}')
        assert step['with']['path'] == path
        assert 'always()' in step['if']


def test_report_downloads_only_small_verdicts_from_the_same_run_and_revision():
    workflow = yaml.load((ROOT / '.github/workflows/post-release.yml').read_text(), Loader=yaml.BaseLoader)
    job = workflow['jobs']['report']
    download, = [row for row in job['steps'] if 'download-artifact@' in row.get('uses', '')]
    assert download['with'] == {
        'pattern': 'nightly-verdict-*-${{ needs.resolve.outputs.revision }}-*',
        'path': '${{ runner.temp }}/nightly-verdicts'}
    assert download['if'] == "github.event_name == 'schedule' || inputs.broad"
    report = job['steps'][-1]
    assert report['if'] == 'always()' and '--verdict-directory' in report['run']
    assert job['permissions']['actions'] == 'read'


def test_fast_required_check_runs_on_every_pr_without_exhaustive_suites():
    workflow = yaml.load((ROOT / '.github/workflows/work-workflows.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['pull_request'] == ''
    job, = workflow['jobs'].values()
    assert job['name'] == 'Fast release checks'
    assert all(key not in job for key in ('needs', 'if', 'continue-on-error'))
    assert all('continue-on-error' not in step for step in job['steps'])
    combined = next(step for step in job['steps'] if step.get('id') == 'fast-checks')
    assert 'scripts/integration_checks.py fast-check' in combined['run']
    assert 'if' not in combined
    from scripts.integration_checks import python_commands
    commands = [command for command, _ in python_commands('full')]
    for name in ('test_post_release_checks.py', 'test_browser_check_runner.py',
                 'test_active_client_diagnostics.py'):
        assert any('tests/' + name in command for command in commands)
    assert not any('playwright' in command for command in commands)
    assets = next(step for step in job['steps'] if step.get('name') == 'Verify committed frontend assets')
    assert 'git diff --exit-code' in assets['run'] and 'if' not in assets


def release_listing(repository):
    return ('release', 'list', '--repo', repository, '--limit', '100',
            '--json', 'tagName,isDraft,isPrerelease,publishedAt')


def test_nightly_freezes_latest_published_release_and_verifies_its_publisher(publication, monkeypatch):
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    publication['responses'][release_listing(repository)] = [publication['release']]
    publication['responses'][('api', f'repos/{repository}/actions/workflows/release.yml/runs'
                              '?branch=main&status=success&per_page=100&page=1')] = {'workflow_runs': [publication['run']]}
    checks.main()
    assert publication['output'].read_text().endswith('revision=' + 'a' * 40 + '\n')
    assert len(publication['downloads']) == 1
    # Frozen release, exact attempt, retained candidate and actual tag; never main HEAD.
    assert publication['calls'][0] == release_listing(repository)
    assert ('api', publication['prefix'] + '/attempts/2') in publication['calls']
    assert publication['calls'][-1][-1].endswith('/git/ref/tags/v0.41.0')


def test_nightly_refuses_a_successful_historical_publisher_for_newer_latest_release(publication, monkeypatch):
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    publication['responses'][release_listing(repository)] = [
        publication['release'], {**publication['release'], 'tagName': 'v0.42.0'}]
    publication['responses'][('api', f'repos/{repository}/actions/workflows/release.yml/runs'
                              '?branch=main&status=success&per_page=100&page=1')] = {'workflow_runs': [publication['run']]}
    with pytest.raises(ValueError, match='does not match the latest published release'):
        checks.main()
    assert 'revision=' not in publication['output'].read_text()
    assert not any('git/ref/tags/' in str(call) for call in publication['calls'])


def test_nightly_selects_the_newest_version_not_the_marker_left_on_the_bridge(publication, monkeypatch):
    # Independent platform delivery publishes every application with
    # latest=false; GitHub's own "latest" marker stays on the earlier bridge.
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    stable = publication['release']
    publication['responses'][release_listing(repository)] = [
        {**stable, 'tagName': 'v0.50.0', 'isDraft': True},        # not published
        {**stable, 'tagName': 'v0.49.0', 'isPrerelease': True},   # not stable
        {**stable, 'tagName': 'v0.9.9'},                           # later repair of an older line
        stable,                                                    # newest stable: 0.41.0 > 0.9.9
        {**stable, 'tagName': 'v0.40.0'},                          # the bridge that GitHub calls latest
        {**stable, 'tagName': 'nightly'}, {'tagName': 'v0.60.0'}, 'v0.61.0',
    ]
    publication['responses'][('api', f'repos/{repository}/actions/workflows/release.yml/runs'
                              '?branch=main&status=success&per_page=100&page=1')] = {'workflow_runs': [publication['run']]}
    checks.main()
    assert publication['output'].read_text().endswith('revision=' + 'a' * 40 + '\n')
    # The marker is never read: every release lookup names a listing or an exact tag.
    assert [call for call in publication['calls'] if call[0] == 'release'] == [
        release_listing(repository),
        ('release', 'view', 'v0.41.0', '--repo', repository, '--json', 'tagName,isDraft,isPrerelease,publishedAt')]


@pytest.mark.parametrize('rows', [[], None, [{'tagName': 'v0.41.0', 'isDraft': True, 'isPrerelease': False}],
                                  [{'tagName': 'v0.41.0', 'isDraft': False, 'isPrerelease': True}]])
def test_nightly_needs_a_stable_published_release(publication, monkeypatch, rows):
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    publication['responses'][release_listing(repository)] = rows
    with pytest.raises(ValueError, match='No stable published release'):
        checks.main()
    assert publication['calls'] == [release_listing(repository)]
    assert not publication['output'].exists()


def test_nightly_pages_past_verified_prepare_only_runs_to_first_actual_publisher(publication, monkeypatch):
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    publication['responses'][release_listing(repository)] = [publication['release']]
    skipped = []
    for index in range(100):
        run = {**publication['run'], 'id': publication['run']['id'] + 100 - index}
        skipped.append(run)
        prefix = f'repos/{repository}/actions/runs/{run["id"]}'
        publication['responses'][('api', prefix + '/attempts/2')] = run
        publication['responses'][('api', '--paginate', '--slurp',
                                  prefix + '/jobs?filter=all&per_page=100')] = [{'jobs': [
            {**publication['release_job'], 'run_id': run['id'], 'conclusion': 'skipped'}]}]
    endpoint = f'repos/{repository}/actions/workflows/release.yml/runs?branch=main&status=success&per_page=100'
    publication['responses'][('api', endpoint + '&page=1')] = {'workflow_runs': skipped}
    publication['responses'][('api', endpoint + '&page=2')] = {'workflow_runs': [publication['run']]}
    checks.main()
    assert ('api', endpoint + '&page=2') in publication['calls']
    assert publication['output'].read_text().splitlines() == [
        'publication_run_id=41183545409', 'publication_run_attempt=2',
        'publication_status=published', 'version=0.41.0', 'tag=v0.41.0', 'revision=' + 'a' * 40]
    assert len(publication['downloads']) == 1
    artifact_reads = [call for call in publication['calls'] if '/artifacts?' in call[-1]]
    assert artifact_reads == [('api', '--paginate', '--slurp',
                               publication['prefix'] + '/artifacts?per_page=100')]


@pytest.mark.parametrize('release_job', ['missing', 'failed'])
def test_nightly_does_not_skip_unverified_publication_evidence(publication, monkeypatch, release_job):
    repository = checks.REPOSITORY
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    publication['responses'][release_listing(repository)] = [publication['release']]
    older = {**publication['run'], 'id': publication['run']['id'] - 1}
    endpoint = f'repos/{repository}/actions/workflows/release.yml/runs?branch=main&status=success&per_page=100&page=1'
    publication['responses'][('api', endpoint)] = {'workflow_runs': [publication['run'], older]}
    if release_job == 'missing':
        publication['jobs'].remove(publication['release_job'])
    else:
        publication['release_job']['conclusion'] = 'failure'
    with pytest.raises(ValueError):
        checks.main()
    assert publication['downloads'] == []
    assert not publication['output'].exists()
    assert all(f'/runs/{older["id"]}' not in call[-1] for call in publication['calls'])


@pytest.mark.parametrize('ref,runs', [('refs/heads/feature', [{}]), ('refs/heads/main', [])])
def test_nightly_cannot_fall_back_to_arbitrary_main_or_missing_publisher(monkeypatch, ref, runs):
    monkeypatch.setattr(checks, 'gh', lambda *args: {'workflow_runs': runs})
    with pytest.raises(ValueError):
        checks.resolve_publication(checks.REPOSITORY, 'schedule', ref, {})


def test_smoke_skips_broad_without_claiming_or_closing_broad_success(monkeypatch):
    value = {name: {'result': 'skipped'} for name in checks.CHECKS}
    for name in checks.SMOKE_CHECKS:
        value[name]['result'] = 'success'
    value['resolve']['outputs'] = {'tag': 'v1.2.3', 'revision': 'a' * 40}
    broad = checks.build_report(value, 'owner/app', '11', '10', scope='broad')
    smoke = checks.build_report(value, 'owner/app', '12', '10', scope='smoke')
    assert smoke['failed'] == []
    assert broad['failed'] == ['readiness', 'python', 'browser', 'integrations']
    assert smoke['marker'] != broad['marker']
    assert '- browser:' not in smoke['body'] and 'separately tracked' in smoke['body']
    calls = []
    def gh(*args, payload=None):
        calls.append((args, payload))
        assert payload is None
        return [[{'number': 10, 'body': broad['body'], 'state': 'open'}]]
    monkeypatch.setattr(checks, 'gh', gh)
    checks.track_report('owner/app', smoke)
    assert len(calls) == 1  # A smoke pass leaves the legacy broad failure untouched.


@pytest.mark.parametrize('outcome', ['failure', 'cancelled', 'skipped', None])
def test_smoke_requires_actual_installed_package_success(outcome):
    value = results()
    if outcome is None:
        value.pop('installed-package')
    else:
        value['installed-package']['result'] = outcome
    assert checks.build_report(value, 'owner/app', '12', '11', scope='smoke')['failed'] == ['installed-package']


def test_broad_report_preserves_independent_success_after_install_failure():
    value = results()
    del value['installed-package']
    value['resolve'] = {'result': 'failure', 'outputs': {
        'tag': 'v1.2.3', 'revision': 'a' * 40,
        'identity_result': 'success', 'install_result': 'failure'}}
    report = checks.build_report(value, 'owner/app', '12', '11', scope='broad')
    assert report['failed'] == ['installed-package']
    assert '- resolve: success' in report['body']
    assert '- browser: success' in report['body']


def test_unknown_scope_cannot_downgrade_required_checks():
    with pytest.raises(ValueError, match='scope'):
        checks.build_report(results(), 'owner/app', '12', '11', scope='typo')


@pytest.mark.parametrize('identity,install,job,failed', [
    ('success', 'success', 'success', []),
    ('success', 'failure', 'failure', ['installed-package']),
    ('success', 'cancelled', 'cancelled', ['installed-package']),
    ('success', 'skipped', 'failure', ['installed-package']),
    ('failure', 'skipped', 'failure', ['resolve', 'installed-package']),
    ('success', 'success', 'failure', ['installed-package']),  # Artifact/summary failure.
])
def test_combined_smoke_job_preserves_each_outcome(identity, install, job, failed):
    value = results()
    del value['installed-package']
    value['resolve'] = {'result': job, 'outputs': {
        'tag': 'v1.2.3', 'revision': 'a' * 40,
        'identity_result': identity, 'install_result': install}}
    report = checks.build_report(value, 'owner/app', '12', '11', scope='smoke')
    assert report['failed'] == failed
    assert f'- resolve: {identity}' in report['body']
    assert 'v1.2.3' in report['body']


@pytest.mark.parametrize('outcome', ['success', 'failure', 'cancelled', 'skipped'])
def test_read_only_summary_never_calls_issue_api_but_keeps_failures(monkeypatch, tmp_path, outcome):
    value = results()
    value['installed-package']['result'] = outcome
    for key, content in {'GITHUB_REPOSITORY': 'owner/app', 'GITHUB_RUN_ID': '12',
                         'RELEASE_RUN_ID': '11', 'RELEASE_RESULTS': json.dumps(value),
                         'VERIFICATION_SCOPE': 'smoke',
                         'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary')}.items():
        monkeypatch.setenv(key, content)
    monkeypatch.setattr(sys, 'argv', ['post_release_checks.py', 'report', '--summary-only'])
    monkeypatch.setattr(checks, 'gh', lambda *a, **k: pytest.fail('Read-only summary called GitHub'))
    if outcome == 'success':
        checks.main()
    else:
        with pytest.raises(SystemExit) as stopped:
            checks.main()
        assert stopped.value.code == 1
    summary = (tmp_path / 'summary').read_text()
    assert f'- installed-package: {outcome}' in summary
    assert 'Broad suites were not run' in summary


@pytest.mark.parametrize('scope', ['smoke', 'broad'])
@pytest.mark.parametrize('summary_only', [False, True])
def test_verified_nonpublication_reports_no_smoke_claim_and_never_tracks_issues(
    monkeypatch, tmp_path, scope, summary_only,
):
    value = {name: {'result': 'skipped'} for name in checks.CHECKS}
    value['resolve'] = {'result': 'success', 'outputs': {
        'publication_status': 'not-published', 'publication_run_id': '11',
        'publication_run_attempt': '2', 'identity_result': 'success', 'install_result': 'skipped'}}
    report = checks.build_report(value, 'owner/app', '12', '11', scope=scope)
    assert report['outcome'] == 'not-published'
    assert report['failed'] == []
    assert 'no release was published' in report['body'].lower()
    assert 'verification were not run' in report['body']
    assert 'installed-package: success' not in report['body']
    monkeypatch.setattr(checks, 'gh', lambda *a, **k: pytest.fail('Nonpublication touched GitHub issues'))
    checks.track_report('owner/app', report)
    for key, content in {'GITHUB_REPOSITORY': 'owner/app', 'GITHUB_RUN_ID': '12',
                         'RELEASE_RUN_ID': '11', 'RELEASE_RESULTS': json.dumps(value),
                         'VERIFICATION_SCOPE': scope,
                         'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary')}.items():
        monkeypatch.setenv(key, content)
    monkeypatch.setattr(sys, 'argv', ['post_release_checks.py', 'report'] + (
        ['--summary-only'] if summary_only else []))
    checks.main()
    assert (tmp_path / 'summary').read_text() == report['body'] + '\n'


@pytest.mark.parametrize('outcome', ['failure', 'cancelled', 'skipped'])
def test_nonpublication_output_cannot_hide_unsuccessful_resolution(outcome):
    value = {name: {'result': 'skipped'} for name in checks.CHECKS}
    value['resolve'] = {'result': outcome, 'outputs': {'publication_status': 'not-published'}}
    report = checks.build_report(value, 'owner/app', '12', '11', scope='smoke')
    assert report.get('outcome') != 'not-published'
    assert report['failed'] == ['resolve', 'installed-package']


@pytest.mark.parametrize('change',[None,'missing-setup','missing-host','private-command','unknown-exe'])
def test_complete_windows_checksum_inventory_is_exact(tmp_path,downloaded_distributions,change):
    extras=native_checksums('windows-x86_64',signed=False)
    setup={name:hashlib.sha256(name.encode()).hexdigest() for name in (
        'AmplifierUnifiedSetup-1.2.3-windows-x64.exe','AmplifierUnifiedSetup-windows-x64.exe',
        'windows-consumer-plan.json','windows-consumer-release.json','WINDOWS_SHA256SUMS')}
    extras.update(setup)
    if change=='missing-setup':extras.pop('windows-consumer-plan.json')
    elif change=='missing-host':extras.pop('amplifier-unified-1.2.3-windows-x86_64.zip')
    elif change=='private-command':extras['amplifier-unified.exe']='a'*64
    elif change=='unknown-exe':extras['other.exe']='a'*64
    entries={**downloaded_distributions,**extras}
    (tmp_path/'SHA256SUMS').write_text(''.join(f'{sha}  {name}\n' for name,sha in entries.items()))
    if change:
        with pytest.raises(ValueError):checks.verify_downloads(tmp_path,'1.2.3')
    else:
        report=checks.verify_downloads(tmp_path,'1.2.3')
        assert report['additionalChecksums']==extras and report['nativeBytesVerified'] is False
