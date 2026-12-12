"""Prepare a maintainer-requested release PR with the existing release owners.

Preparation has read-only credentials. The separate request job consumes only a
bounded source patch, creates a draft PR and dispatches the ordinary Fast check.
A maintainer merges that PR through the repository's existing rules.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release

METADATA = ('pyproject.toml', 'amplifier_web/__init__.py', 'uv.lock',
            'amplifier_web/release-notes.json')
FAST = 'work-workflows.yml'
MARKER = '<!-- amplifier-release-request:'


def run(*args, root=None, data=None, env=None):
    completed = subprocess.run(args, cwd=root, input=data, capture_output=True,
                               env=env, timeout=120)
    if completed.returncode:
        # Keep a closed status code for diagnosis, never arbitrary CLI output
        # that could include credentials or request data.
        status = re.search(rb'\(HTTP ([1-5][0-9]{2})\)', completed.stderr or b'')
        detail = f' (HTTP {status[1].decode()})' if status else ''
        raise ValueError(f'{args[0]} {args[1]} failed{detail}; inspect this request before retrying')
    return completed.stdout


def git(root, *args):
    return run('git', *args, root=root).decode().strip()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def write(path, value):
    path.write_bytes(encode(value))


class GitHub:
    def __init__(self, repository):
        if not re.fullmatch(r'[\w.-]+/[\w.-]+', repository):
            raise ValueError('Expected one GitHub repository')
        self.repository = repository

    def call(self, path, *, method='GET', value=None):
        command = ['gh', 'api', '--method', method,
                   f'repos/{self.repository}/{path}']
        data = None
        if value is not None:
            command += ['--input', '-']
            data = encode(value)
        raw = run(*command, data=data)
        return json.loads(raw) if raw.strip() else None

    def pages(self, path):
        result = []
        for page in range(1, 11):
            values = self.call(path + ('&' if '?' in path else '?') +
                               f'per_page=100&page={page}')
            if not isinstance(values, list):
                raise ValueError('Expected a GitHub result list')
            result.extend(values)
            if len(values) < 100:
                return result
        raise ValueError('Release request lookup exceeded its bound; inspect repository activity')


def selected_version(current, choice):
    values = tuple(map(int, current.split('.')))
    if choice == 'patch':
        chosen = f'{values[0]}.{values[1]}.{values[2] + 1}'
    elif choice == 'minor':
        chosen = f'{values[0]}.{values[1] + 1}.0'
    elif re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', choice):
        chosen = choice
    else:
        raise ValueError('Version must be patch, minor, or an explicit stable version such as 0.143.2')
    if tuple(map(int, chosen.split('.'))) <= values:
        raise ValueError('The requested version must be newer than the selected main version')
    return chosen


def notes(root, inputs, version, created):
    lines = [line.strip() for line in inputs.get('notes', '').splitlines() if line.strip()]
    if not lines:
        raise ValueError('Describe at least one user-facing change in the release notes')
    if len(lines) == 1:
        title, changes = f"What's new in {version}", [re.sub(r'^[-*] ', '', lines[0])]
    else:
        title, changes = lines[0], [re.sub(r'^[-*] ', '', line) for line in lines[1:]]
    entry = {'version': version, 'title': title, 'changes': changes,
             'date': datetime.fromisoformat(created.replace('Z', '+00:00')).date().isoformat()}
    assessment = inputs.get('notice_assessment', 'none')
    detail = inputs.get('notices', '').strip()
    if assessment == 'structured-entry':
        entry['notices'] = json.loads(detail)
        if not entry['notices']:
            raise ValueError('High-impact changes require at least one authored notice')
    elif assessment != 'none' or detail:
        raise ValueError('Choose no high-impact change, or provide the authored notices JSON array')
    release.notes_module(root).parse(json.dumps({'schemaVersion': 1, 'releases': [entry]}), version)
    return entry


def matching_ref(api, kind, name):
    values = api.call(f'git/matching-refs/{kind}/{name}')
    exact = [row for row in values if row.get('ref') == f'refs/{kind}/{name}']
    if len(exact) > 1:
        raise ValueError('Ambiguous Git reference')
    return exact[0]['object']['sha'] if exact else None


def require_available(api, branch, version):
    if matching_ref(api, 'tags', 'v' + version):
        raise ValueError('This version is already tagged; published versions are immutable')
    for pr in api.pages('pulls?state=open&base=main'):
        if pr['head']['ref'] == branch and pr['head']['repo']['full_name'] == api.repository:
            continue
        if any(row['filename'] == 'amplifier_web/__init__.py'
               for row in api.pages(f"pulls/{pr['number']}/files")):
            raise ValueError(f"Another release change is already open: {pr['html_url']}")


def plan(root, event, env, api):
    if env.get('GITHUB_EVENT_NAME') != 'workflow_dispatch' or env.get('GITHUB_REF') != 'refs/heads/main':
        raise ValueError('Run Release request on the main branch')
    base = git(root, 'rev-parse', 'HEAD')
    if base != env.get('GITHUB_SHA') or not re.fullmatch('[a-f0-9]{40}', base):
        raise ValueError('The checkout must match the immutable request source')
    run_id = env.get('GITHUB_RUN_ID', '')
    if not re.fullmatch('[1-9][0-9]*', run_id):
        raise ValueError('Expected the original Actions request ID')
    original = api.call('actions/runs/' + run_id)
    if (original['head_sha'] != base or original['event'] != 'workflow_dispatch'
            or original['path'] != '.github/workflows/release-request.yml'):
        raise ValueError('Request provenance does not match this workflow and source')
    inputs = event.get('inputs', {})
    version = selected_version(release.version_at(root), inputs.get('version', 'patch').strip())
    entry = notes(root, inputs, version, original['created_at'])
    branch = 'codex/release-request-' + run_id
    previous = matching_ref(api, 'heads', branch)
    if not previous and api.call('git/ref/heads/main')['object']['sha'] != base:
        raise ValueError('Main advanced while this request queued; start a new request from current main')
    if not previous:
        require_available(api, branch, version)
    return {'schemaVersion': 1, 'repository': api.repository, 'requestRun': int(run_id),
            'base': base, 'branch': branch, 'version': version,
            'createdAt': original['created_at'], 'notes': entry,
            'highImpactAssessment': inputs.get('notice_assessment', 'none'),
            'inputSha256': sha(encode(inputs))}


def allowed(name):
    path = PurePosixPath(name)
    return (not path.is_absolute() and '..' not in path.parts
            and (name in METADATA or name.startswith('amplifier_web/static/')))


def seal(root, directory):
    chosen = json.loads((directory / 'plan.json').read_text())
    if git(root, 'rev-parse', 'HEAD') != chosen['base']:
        raise ValueError('Prepared source moved away from the request base')
    names = set(filter(None, (git(root, 'diff', '--name-only', 'HEAD') + '\n' +
                             git(root, 'ls-files', '--others', '--exclude-standard')).splitlines()))
    if not names or not all(allowed(name) for name in names):
        raise ValueError('Preparation changed files outside release metadata and generated assets')
    if any((root / name).is_symlink() for name in names):
        raise ValueError('Release preparation cannot introduce symlinks')
    if release.version_at(root) != chosen['version']:
        raise ValueError('Prepared package version does not match the request')
    git(root, 'add', '--', *METADATA, 'amplifier_web/static')
    patch = run('git', 'diff', '--cached', '--binary', 'HEAD', root=root)
    (directory / 'source.patch').write_bytes(patch)
    result = {'schemaVersion': 1, 'planSha256': sha((directory / 'plan.json').read_bytes()),
              'patchSha256': sha(patch), 'tree': git(root, 'write-tree'),
              'paths': sorted(names)}
    write(directory / 'prepared.json', result)
    return result


def pr_state(pr):
    body = pr.get('body') or ''
    if body.count(MARKER) != 1:
        raise ValueError('Existing release PR has no unambiguous request identity')
    return json.loads(body.split(MARKER, 1)[1].split(' -->', 1)[0])


def pr_body(root, chosen, state):
    entry = chosen['notes']
    return ('Prepared by the GitHub-hosted release request from `' + chosen['base'] + '`.\n\n'
            + release.notes_module(root).markdown([dict(entry, notices=entry.get('notices', []))], chosen['version'])
            + '\n## Validation\n\nCanonical release preparation/build and locked dependency dry-run completed. '
              'The ordinary **Fast release checks** is dispatched on this exact branch. '
              'Its result is separate from preparation.\n\n'
              'Mark this draft ready and merge through the normal repository rules after the check passes. '
              'Merging starts the existing publisher and subsequent delivery. '
              'No source or release protection has been bypassed.\n\n'
            + 'High-impact notice assessment: ' + chosen['highImpactAssessment'] + '.\n\n'
            + MARKER + json.dumps(state, sort_keys=True, separators=(',', ':')) + ' -->\n')


def fast_runs(api, chosen, head):
    result = api.call('actions/workflows/' + FAST + '/runs?event=workflow_dispatch&branch='
                      + chosen['branch'] + '&per_page=100')
    return [row for row in result['workflow_runs']
            if row['head_sha'] == head and row['event'] == 'workflow_dispatch'
            and row['path'] == '.github/workflows/' + FAST]


def request(root, directory, event, env, api, *, sleep=time.sleep):
    chosen = json.loads((directory / 'plan.json').read_text())
    prepared = json.loads((directory / 'prepared.json').read_text())
    patch = (directory / 'source.patch').read_bytes()
    expected = plan(root, event, env, api)
    if chosen != expected or prepared['planSha256'] != sha(encode(chosen)) or prepared['patchSha256'] != sha(patch):
        raise ValueError('Prepared artifacts do not match this exact release request')
    run('git', 'apply', '--index', '-', root=root, data=patch)
    names = git(root, 'diff', '--cached', '--name-only').splitlines()
    if sorted(names) != prepared['paths'] or not all(allowed(name) for name in names):
        raise ValueError('Prepared patch includes an unexpected source change')
    if git(root, 'write-tree') != prepared['tree']:
        raise ValueError('Prepared tree differs from the original build output')
    commit_env = dict(os.environ, GIT_AUTHOR_NAME='github-actions[bot]',
                      GIT_AUTHOR_EMAIL='41898282+github-actions[bot]@users.noreply.github.com',
                      GIT_COMMITTER_NAME='github-actions[bot]',
                      GIT_COMMITTER_EMAIL='41898282+github-actions[bot]@users.noreply.github.com',
                      GIT_AUTHOR_DATE=chosen['createdAt'], GIT_COMMITTER_DATE=chosen['createdAt'])
    message = f"Release {chosen['version']}\n\nHosted request {chosen['requestRun']}\nInputs: {chosen['inputSha256']}\n"
    head = run('git', 'commit-tree', prepared['tree'], '-p', chosen['base'],
               root=root, data=message.encode(), env=commit_env).decode().strip()
    previous = matching_ref(api, 'heads', chosen['branch'])
    if previous and previous != head:
        raise ValueError('The existing request branch changed; inspect it rather than replacing it')
    if not previous:
        if api.call('git/ref/heads/main')['object']['sha'] != chosen['base']:
            raise ValueError('Main advanced before branch publication; start a new request')
        run('git', 'push', 'origin', head + ':refs/heads/' + chosen['branch'], root=root)
    if matching_ref(api, 'heads', chosen['branch']) != head:
        raise ValueError('Published branch readback differs')
    write(directory / 'branch-result.json', {'branch': chosen['branch'], 'head': head,
          'tree': prepared['tree'], 'base': chosen['base'],
          'url': f"https://github.com/{api.repository}/tree/{head}"})
    state = {'run': chosen['requestRun'], 'base': chosen['base'], 'head': head,
             'tree': prepared['tree'], 'inputSha256': chosen['inputSha256'], 'fastDispatchRequested': False}
    prs = api.pages('pulls?state=all&head=' + api.repository.split('/')[0] + ':' + chosen['branch'])
    if len(prs) > 1:
        raise ValueError('Multiple PRs claim this release request branch')
    if prs:
        pr = prs[0]
        old = pr_state(pr)
        if ({k: v for k, v in old.items() if k != 'fastDispatchRequested'}
                != {k: v for k, v in state.items() if k != 'fastDispatchRequested'}
                or pr['head']['sha'] != head or pr['base']['ref'] != 'main'):
            raise ValueError('Existing PR identity differs from this prepared request')
        state = old
        if pr['state'] != 'open':
            return {'status': 'existing-closed-request', 'pr': pr['html_url'], 'head': head}
    else:
        require_available(api, chosen['branch'], chosen['version'])
        body = pr_body(root, chosen, state)
        (directory / 'maintainer-pr-body.md').write_text(body, encoding='utf-8')
        try:
            pr = api.call('pulls', method='POST', value={
                'title': f"Release {chosen['version']}: {chosen['notes']['title']}",
                'head': chosen['branch'], 'base': 'main', 'draft': True, 'body': body})
        except ValueError as error:
            compare = f"https://github.com/{api.repository}/compare/main...{chosen['branch']}?expand=1"
            write(directory / 'pr-creation-failure.json', {
                'branch': chosen['branch'], 'head': head, 'compareUrl': compare, 'error': str(error)})
            if env.get('GITHUB_STEP_SUMMARY'):
                with open(env['GITHUB_STEP_SUMMARY'], 'a') as summary:
                    summary.write('## Prepared release branch retained\n\n'
                        f'PR creation was not confirmed: {error}\n\n'
                        'Check for an existing PR from this branch before creating one. '
                        f'If none exists, [open the prepared branch in GitHub]({compare}) '
                        'and use `maintainer-pr-body.md` from the request-result artifact. '
                        'Its ordinary PR checks start normally; do not repeat preparation.\n\n'
                        f'Exact prepared head: `{head}`. No token or protection was changed.\n')
            raise ValueError(f"Branch {chosen['branch']} is preserved, but PR creation was not confirmed: {error}. "
                             'Inspect the run summary and retained result before retrying. '
                             'A policy refusal may require an administrator to allow Actions to create PRs; '
                             'a maintainer can instead open the prepared branch. No token or protection was changed.') from error
    result = {'status': 'draft-pr-created', 'pr': pr['html_url'], 'number': pr['number'],
              'head': head, 'tree': prepared['tree'], 'version': chosen['version']}
    write(directory / 'request-result.json', result)
    runs = fast_runs(api, chosen, head)
    if not runs:
        if state['fastDispatchRequested']:
            raise ValueError('An earlier Fast dispatch was requested but no run is visible. '
                             'Inspect Actions before another dispatch; the original PR is preserved.')
        state['fastDispatchRequested'] = True
        api.call(f"pulls/{pr['number']}", method='PATCH', value={'body': pr_body(root, chosen, state)})
        if matching_ref(api, 'heads', chosen['branch']) != head:
            raise ValueError('The request branch changed before Fast dispatch; inspect the PR')
        api.call('actions/workflows/' + FAST + '/dispatches', method='POST', value={'ref': chosen['branch']})
        for _ in range(6):
            runs = fast_runs(api, chosen, head)
            if runs:
                break
            sleep(5)
    if not runs:
        raise ValueError('Fast dispatch accepted but not yet visible; inspect Actions before retrying')
    result.update(status='awaiting-normal-pr-merge', checks=[
        {key: row.get(key) for key in ('id', 'run_attempt', 'status', 'conclusion', 'html_url')}
        for row in runs])
    write(directory / 'request-result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan', 'seal', 'request'])
    parser.add_argument('--directory', type=Path, required=True)
    args = parser.parse_args()
    root, directory = Path.cwd(), args.directory
    directory.mkdir(parents=True, exist_ok=True)
    try:
        if args.command == 'seal':
            result = seal(root, directory)
        else:
            env = os.environ
            event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text())
            api = GitHub(env['GITHUB_REPOSITORY'])
            if args.command == 'plan':
                result = plan(root, event, env, api)
                write(directory / 'plan.json', result)
                write(directory / 'notes.json', result['notes'])
                with open(env['GITHUB_OUTPUT'], 'a') as output:
                    output.write(f"version={result['version']}\nbase={result['base']}\n")
            else:
                result = request(root, directory, event, env, api)
                with open(env['GITHUB_STEP_SUMMARY'], 'a') as summary:
                    summary.write(f"Release request: {result['pr']}\n\nHead: `{result['head']}`\n\n"
                                  'Inspect the ordinary Fast result, mark the draft ready, and merge '
                                  'through existing repository rules. Publication follows the merge.\n')
                    for check in result.get('checks', []):
                        summary.write(f"\n- [Fast run {check['id']}]({check['html_url']}): {check['status']} / {check['conclusion'] or 'pending'}\n")
        print(json.dumps(result))
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
        write(directory / 'failure.json', {'stage': args.command, 'error': str(error)})
        parser.exit(1, f'Release request stopped: {error}\n')


if __name__ == '__main__':
    main()
