"""Hosted release requests keep actual source/check identities and ordinary rules."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('release_request', ROOT / 'scripts/release_request.py')
request = importlib.util.module_from_spec(spec)
spec.loader.exec_module(request)


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, text=True, stderr=subprocess.PIPE).strip()


class API:
    repository = 'microsoft/amplifier-unified'

    def __init__(self, origin, base):
        self.origin, self.base = origin, base
        self.prs, self.runs, self.writes = [], [], []
        self.original = {'head_sha': base, 'event': 'workflow_dispatch',
                         'path': '.github/workflows/release-request.yml',
                         'created_at': '2026-12-12T23:59:59Z'}
        self.refuse_pr = self.uncertain_dispatch = False
        self.files = {}

    def call(self, path, *, method='GET', value=None):
        if method != 'GET':
            self.writes.append((path, method, value))
        if path == 'actions/runs/123':
            return self.original.copy()
        if path == 'git/ref/heads/main':
            return {'object': {'sha': git(self.origin, 'rev-parse', 'main')}}
        if path.startswith('git/matching-refs/'):
            name = path.removeprefix('git/matching-refs/')
            lines = git(self.origin, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/' + name)
            return [{'ref': row.split()[0], 'object': {'sha': row.split()[1]}}
                    for row in lines.splitlines()]
        if path.startswith('actions/workflows/work-workflows.yml/runs?'):
            return {'workflow_runs': self.runs.copy()}
        if path == 'pulls' and method == 'POST':
            if self.refuse_pr:
                raise ValueError('GitHub refused')
            pr = {'number': 7, 'html_url': 'https://github.com/microsoft/amplifier-unified/pull/7',
                  'body': value['body'], 'draft': value['draft'], 'state': 'open',
                  'head': {'ref': value['head'], 'sha': git(self.origin, 'rev-parse', value['head']),
                           'repo': {'full_name': self.repository}},
                  'base': {'ref': value['base']}}
            self.prs.append(pr)
            return pr
        if path == 'pulls/7' and method == 'PATCH':
            self.prs[0].update(value)
            return self.prs[0]
        if path == 'actions/workflows/work-workflows.yml/dispatches' and method == 'POST':
            if self.uncertain_dispatch:
                raise ValueError('Uncertain transport')
            self.runs.append({'id': 456, 'run_attempt': 1, 'status': 'queued', 'conclusion': None,
                              'html_url': 'https://github.com/microsoft/amplifier-unified/actions/runs/456',
                              'head_sha': git(self.origin, 'rev-parse', value['ref']),
                              'event': 'workflow_dispatch', 'path': '.github/workflows/work-workflows.yml'})
            return None
        raise AssertionError((path, method, value))

    def pages(self, path):
        if path == 'pulls?state=open&base=main':
            return [pr for pr in self.prs if pr['state'] == 'open']
        if path.startswith('pulls?state=all&head='):
            return [pr for pr in self.prs if pr['head']['ref'] == path.split(':')[-1]]
        if path.endswith('/files'):
            return self.files.get(path, [])
        raise AssertionError(path)


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    origin, root, output = tmp_path / 'origin.git', tmp_path / 'source', tmp_path / 'output'
    origin.mkdir(); root.mkdir(); output.mkdir()
    git(origin, 'init', '--bare', '--initial-branch=main')
    git(root, 'init', '--initial-branch=main')
    git(root, 'config', 'user.name', 'Release test')
    git(root, 'config', 'user.email', 'release@example.test')
    (root / '.gitignore').write_text('__pycache__/\n')
    (root / 'amplifier_web/static').mkdir(parents=True)
    (root / 'amplifier_web/__init__.py').write_text('__version__ = "0.143.1"\n')
    (root / 'pyproject.toml').write_text('[project]\nname = "amplifier-unified"\nversion = "0.143.1"\n')
    (root / 'uv.lock').write_text('version = 1\n')
    (root / 'amplifier_web/release-notes.json').write_text('{"schemaVersion":1,"releases":[]}\n')
    (root / 'amplifier_web/static/index.html').write_text('original')
    shutil.copyfile(ROOT / 'amplifier_web/release_notes.py', root / 'amplifier_web/release_notes.py')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'Original main')
    git(root, 'remote', 'add', 'origin', str(origin))
    git(root, 'push', '-u', 'origin', 'main')
    base = git(root, 'rev-parse', 'HEAD')
    env = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REF': 'refs/heads/main',
           'GITHUB_SHA': base, 'GITHUB_RUN_ID': '123'}
    event = {'inputs': {'version': 'patch', 'notes': 'Better images\n- Read image attachments reliably.',
                        'notice_assessment': 'none', 'notices': ''}}
    api = API(origin, base)
    monkeypatch.setattr(request.release, 'version_at', lambda folder: request.release.package_version(
        (folder / 'pyproject.toml').read_text(), (folder / 'amplifier_web/__init__.py').read_text()))
    return root, output, event, env, api


def prepare(candidate):
    root, output, event, env, api = candidate
    chosen = request.plan(root, event, env, api)
    request.write(output / 'plan.json', chosen)
    for path in request.METADATA:
        file = root / path
        if path == 'amplifier_web/release-notes.json':
            request.write(file, {'schemaVersion': 1, 'releases': [chosen['notes']]})
        else:
            file.write_text(file.read_text().replace('0.143.1', chosen['version']) + '# prepared\n')
    (root / 'amplifier_web/static/new.js').write_text('selected client output')
    request.seal(root, output)
    return chosen


def clean_writer(candidate, name='writer'):
    root, _, _, env, api = candidate
    destination = root.parent / name
    git(root.parent, 'clone', str(api.origin), str(destination))
    git(destination, 'checkout', '--detach', env['GITHUB_SHA'])
    return destination


@pytest.mark.parametrize(('choice', 'expected'), [('patch', '0.143.2'), ('minor', '0.144.0'), ('1.0.0', '1.0.0')])
def test_version_selection(choice, expected):
    assert request.selected_version('0.143.1', choice) == expected


@pytest.mark.parametrize('choice', ['0.143.1', '0.142.99', 'latest', '01.144.0', '0.144.0;whoami', ''])
def test_version_refuses_reuse_downgrade_and_non_versions(choice):
    with pytest.raises(ValueError):
        request.selected_version('0.143.1', choice)


def test_plain_notes_use_canonical_schema_and_original_cut_date(candidate):
    root, _, event, env, api = candidate
    chosen = request.plan(root, event, env, api)
    assert chosen['notes'] == {'version': '0.143.2', 'title': 'Better images',
                                'changes': ['Read image attachments reliably.'], 'date': '2026-12-12'}
    assert chosen['branch'] == 'codex/release-request-123'
    assert chosen == request.plan(root, event, env, api)
    assert not api.writes


def test_single_line_workflow_form_is_one_change_with_neutral_version_title(candidate):
    root, _, event, env, api = candidate
    event['inputs']['notes'] = 'Gemini can read image attachments reliably.'
    chosen = request.plan(root, event, env, api)
    assert chosen['notes'] == {
        'version': '0.143.2', 'title': "What's new in 0.143.2",
        'changes': ['Gemini can read image attachments reliably.'], 'date': '2026-12-12'}
    assert chosen['highImpactAssessment'] == 'none'
    assert not api.writes


def test_high_impact_notices_are_explicit_canonical_entries(candidate):
    root, _, event, env, api = candidate
    event['inputs'].update(notice_assessment='structured-entry', notices=json.dumps([
        {'id': 'changed-setting', 'title': 'Changed default', 'detail': 'The default changes.',
         'action': 'Review your setting.'}]))
    chosen = request.plan(root, event, env, api)
    assert chosen['notes']['notices'][0]['action'] == 'Review your setting.'


@pytest.mark.parametrize('change', [
    {'notes': '  \n '}, {'notice_assessment': 'structured-entry', 'notices': '[]'},
    {'notice_assessment': 'structured-entry', 'notices': '[{"title":"missing other fields"}]'},
    {'notices': '[{}]'}, {'notice_assessment': 'yes'},
])
def test_invalid_notes_stop_before_any_effect(candidate, change):
    root, _, event, env, api = candidate
    event['inputs'].update(change)
    with pytest.raises(ValueError):
        request.plan(root, event, env, api)
    assert not api.writes


@pytest.mark.parametrize(('key', 'value'), [('GITHUB_EVENT_NAME', 'pull_request'),
                                         ('GITHUB_REF', 'refs/heads/other'), ('GITHUB_SHA', 'f' * 40)])
def test_request_binds_current_main_dispatch(candidate, key, value):
    root, _, event, env, api = candidate
    env[key] = value
    with pytest.raises(ValueError):
        request.plan(root, event, env, api)
    assert not api.writes


def test_existing_published_version_and_other_release_pr_block_preparation(candidate):
    root, _, event, env, api = candidate
    git(api.origin, 'tag', 'v0.143.2', env['GITHUB_SHA'])
    with pytest.raises(ValueError, match='already tagged'):
        request.plan(root, event, env, api)
    git(api.origin, 'tag', '-d', 'v0.143.2')
    api.prs.append({'number': 9, 'state': 'open', 'head': {'ref': 'another', 'repo': {'full_name': api.repository}},
                    'html_url': 'https://github.com/microsoft/amplifier-unified/pull/9'})
    api.files['pulls/9/files'] = [{'filename': 'amplifier_web/__init__.py'}]
    with pytest.raises(ValueError, match='Another release change'):
        request.plan(root, event, env, api)


@pytest.mark.parametrize('name', ['scripts/other.py', '.github/workflows/release.yml', 'untracked.txt'])
def test_preparation_refuses_unrelated_source_changes(candidate, name):
    root, output, _, _, _ = candidate
    prepare(candidate)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('not release metadata')
    with pytest.raises(ValueError, match='outside release metadata'):
        request.seal(root, output)


def test_exact_prepared_patch_creates_draft_and_real_fast_then_reuses_both(candidate):
    chosen = prepare(candidate)
    _, output, event, env, api = candidate
    result = request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    assert result['status'] == 'awaiting-normal-pr-merge'
    assert result['checks'][0]['id'] == 456
    assert api.prs[0]['draft'] is True
    assert request.pr_state(api.prs[0])['head'] == result['head']
    assert request.pr_state(api.prs[0])['fastDispatchRequested'] is True
    assert git(api.origin, 'show', result['head'] + ':amplifier_web/static/new.js') == 'selected client output'
    writes = list(api.writes)
    repeated = request.request(clean_writer(candidate, 'second'), output, event, env, api, sleep=lambda _: None)
    assert repeated == result
    assert api.writes == writes
    assert len([row for row in api.writes if row[0].endswith('/dispatches')]) == 1
    assert chosen['base'] == git(api.origin, 'rev-parse', result['head'] + '^')


def test_uncertain_dispatch_does_not_automatically_dispatch_again(candidate):
    prepare(candidate)
    _, output, event, env, api = candidate
    api.uncertain_dispatch = True
    with pytest.raises(ValueError, match='Uncertain'):
        request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    assert request.pr_state(api.prs[0])['fastDispatchRequested'] is True
    api.uncertain_dispatch = False
    with pytest.raises(ValueError, match='earlier Fast dispatch'):
        request.request(clean_writer(candidate, 'second'), output, event, env, api, sleep=lambda _: None)
    assert len([row for row in api.writes if row[0].endswith('/dispatches')]) == 1


def test_failed_original_fast_is_not_retried_or_reclassified(candidate):
    prepare(candidate)
    _, output, event, env, api = candidate
    request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    api.runs[0].update(status='completed', conclusion='failure')
    before = list(api.writes)
    result = request.request(clean_writer(candidate, 'second'), output, event, env, api, sleep=lambda _: None)
    assert result['checks'][0]['conclusion'] == 'failure'
    assert api.writes == before


def test_token_pr_policy_refusal_keeps_original_branch_and_asks_no_new_token(candidate):
    chosen = prepare(candidate)
    _, output, event, env, api = candidate
    api.refuse_pr = True
    env['GITHUB_STEP_SUMMARY'] = str(output / 'summary.md')
    with pytest.raises(ValueError, match='PR creation was not confirmed'):
        request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    head = git(api.origin, 'rev-parse', chosen['branch'])
    assert not api.runs
    failure = json.loads((output / 'pr-creation-failure.json').read_text())
    assert failure['head'] == head and failure['branch'] == chosen['branch']
    assert failure['error'] == 'GitHub refused'
    summary = (output / 'summary.md').read_text()
    assert head in summary and failure['compareUrl'] in summary
    assert 'Check for an existing PR' in summary and 'do not repeat preparation' in summary
    assert request.pr_state({'body': (output / 'maintainer-pr-body.md').read_text()})['head'] == head


def test_command_failure_keeps_only_closed_http_status(monkeypatch):
    monkeypatch.setattr(request.subprocess, 'run', lambda *args, **kwargs:
        subprocess.CompletedProcess(args, 1, b'private stdout', b'gh: private credential (HTTP 403)'))
    with pytest.raises(ValueError) as error:
        request.run('gh', 'api', 'repos/example/repo/pulls')
    assert 'HTTP 403' in str(error.value)
    assert 'private' not in str(error.value) and 'credential' not in str(error.value)


def test_changed_prepared_patch_cannot_publish(candidate):
    prepare(candidate)
    _, output, event, env, api = candidate
    with (output / 'source.patch').open('ab') as stream:
        stream.write(b'changed')
    with pytest.raises(ValueError, match='Prepared artifacts'):
        request.request(clean_writer(candidate), output, event, env, api)
    assert not api.writes


def test_main_advance_refuses_a_new_request_before_effects(candidate, monkeypatch):
    root, _, event, env, api = candidate
    original = api.call
    monkeypatch.setattr(api, 'call', lambda path, **kw: {'object': {'sha': 'f' * 40}}
                        if path == 'git/ref/heads/main' else original(path, **kw))
    with pytest.raises(ValueError, match='Main advanced'):
        request.plan(root, event, env, api)
    assert not api.writes


def test_closed_original_request_is_returned_without_new_pr_or_check(candidate):
    chosen = prepare(candidate)
    _, output, event, env, api = candidate
    first = request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    api.prs[0]['state'] = 'closed'
    git(api.origin, 'tag', 'v' + chosen['version'], first['head'])
    writes = list(api.writes)
    result = request.request(clean_writer(candidate, 'second'), output, event, env, api, sleep=lambda _: None)
    assert result == {'status': 'existing-closed-request', 'pr': first['pr'], 'head': first['head']}
    assert api.writes == writes


def test_changed_request_branch_is_never_replaced(candidate):
    chosen = prepare(candidate)
    _, output, event, env, api = candidate
    first = request.request(clean_writer(candidate), output, event, env, api, sleep=lambda _: None)
    git(api.origin, 'update-ref', 'refs/heads/' + chosen['branch'], env['GITHUB_SHA'], first['head'])
    writes = list(api.writes)
    with pytest.raises(ValueError, match='existing request branch changed'):
        request.request(clean_writer(candidate, 'second'), output, event, env, api, sleep=lambda _: None)
    assert git(api.origin, 'rev-parse', chosen['branch']) == env['GITHUB_SHA']
    assert api.writes == writes


def test_even_a_rehashed_patch_cannot_add_executable_source(candidate):
    prepare(candidate)
    _, output, event, env, api = candidate
    patch = (output / 'source.patch').read_bytes() + (
        b'diff --git a/scripts/unexpected.py b/scripts/unexpected.py\n'
        b'new file mode 100644\n--- /dev/null\n+++ b/scripts/unexpected.py\n'
        b'@@ -0,0 +1 @@\n+raise RuntimeError("not executed")\n')
    (output / 'source.patch').write_bytes(patch)
    prepared = json.loads((output / 'prepared.json').read_text())
    prepared['patchSha256'] = request.sha(patch)
    prepared['paths'].append('scripts/unexpected.py')
    prepared['paths'].sort()
    request.write(output / 'prepared.json', prepared)
    with pytest.raises(ValueError, match='unexpected source change'):
        request.request(clean_writer(candidate), output, event, env, api)
    assert not api.writes


def test_generated_symlink_is_refused(candidate):
    root, output, _, _, _ = candidate
    prepare(candidate)
    (root / 'amplifier_web/static/new.js').unlink()
    (root / 'amplifier_web/static/new.js').symlink_to(root / 'pyproject.toml')
    with pytest.raises(ValueError, match='symlinks'):
        request.seal(root, output)


def test_workflow_separates_preparation_credentials_and_preserves_real_check_owner():
    workflow = yaml.safe_load((ROOT / '.github/workflows/release-request.yml').read_text())
    trigger = workflow.get('on', workflow.get(True))
    assert set(trigger) == {'workflow_dispatch'}
    assert trigger['workflow_dispatch']['inputs']['version']['default'] == 'patch'
    prepare_job, writer = workflow['jobs']['prepare'], workflow['jobs']['request']
    assert prepare_job['permissions'] == {'contents': 'read', 'pull-requests': 'read', 'actions': 'read'}
    assert prepare_job['steps'][0]['with']['persist-credentials'] is False
    canonical = next(step for step in prepare_job['steps']
                     if step.get('name') == 'Prepare release metadata and assets through their existing owner')
    assert canonical['shell'] == 'bash'  # Explicit Actions bash supplies -eo pipefail for both tee pipelines.
    assert writer['permissions'] == {'contents': 'write', 'pull-requests': 'write', 'actions': 'write'}
    assert writer['needs'] == 'prepare'
    assert all(job['runs-on'] == 'ubuntu-latest' for job in workflow['jobs'].values())
    source = (ROOT / 'scripts/release_request.py').read_text()
    assert 'commit-tree' in source and "'git', 'push', 'origin'" in source
    assert 'gh pr merge' not in source and 'statuses/' not in source
    actual = yaml.safe_load((ROOT / '.github/workflows/work-workflows.yml').read_text())
    assert 'workflow_dispatch' in actual.get('on', actual.get(True))
    assert actual['jobs']['integration']['name'] == 'Fast release checks'
