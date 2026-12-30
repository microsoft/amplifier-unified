"""Prepare a maintainer-requested release PR with the existing release owners.

Preparation has read-only credentials. The separate request job consumes only a
bounded source patch, creates a draft PR and dispatches the ordinary Fast check.
A maintainer merges that PR through the repository's existing rules.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import release

METADATA = ('pyproject.toml', 'amplifier_web/__init__.py', 'uv.lock',
            'amplifier_web/release-notes.json')
FAST = 'work-workflows.yml'
MARKER = '<!-- amplifier-release-request:'
DELIVERY_MODES = ('auto-retain-runtime', 'defer-for-runtime-refresh')
DRIFT_CORE_REPOS = (
    'microsoft/amplifier-foundation',
    'microsoft/amplifier-bundle-work',
    'microsoft/amplifier-bundle-skills',
    'microsoft/amplifier-bundle-context-managed',
)
DRIFT_CALL_TIMEOUT = 8
DRIFT_OVERALL_DEADLINE = 25


def run(*args, root=None, data=None, env=None, timeout=120):
    completed = subprocess.run(args, cwd=root, input=data, capture_output=True,
                               env=env, timeout=timeout)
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
    delivery_mode = (inputs.get('delivery_mode') or 'auto-retain-runtime').strip()
    if delivery_mode not in DELIVERY_MODES:
        raise ValueError(f"Unsupported delivery_mode {delivery_mode!r}; choose one of {', '.join(DELIVERY_MODES)}")
    entry = notes(root, inputs, version, original['created_at'])
    branch = 'codex/release-request-' + run_id
    previous = matching_ref(api, 'heads', branch)
    if not previous and api.call('git/ref/heads/main')['object']['sha'] != base:
        raise ValueError('Main advanced while this request queued; start a new request from current main')
    if not previous:
        require_available(api, branch, version)
    return {'schemaVersion': 1, 'repository': api.repository, 'requestRun': int(run_id),
            'base': base, 'branch': branch, 'version': version,
            'deliveryMode': delivery_mode,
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
    delivery_mode = chosen.get('deliveryMode', 'auto-retain-runtime')
    delivery_line = (
        'Delivery mode: `defer-for-runtime-refresh` (`pyproject.toml` marks this version so automatic '
        '`workflow_run` delivery defers until all six fresh native candidates are built and delivered via '
        '`scripts/refresh_runtimes.py`).\n\n'
        if delivery_mode == 'defer-for-runtime-refresh'
        else 'Delivery mode: `auto-retain-runtime` (merges start publication and automatic delivery reusing the '
             'current compatible packaged runtime).\n\n'
    )
    return ('Prepared by the GitHub-hosted release request from `' + chosen['base'] + '`.\n\n'
            + release.notes_module(root).markdown([dict(entry, notices=entry.get('notices', []))], chosen['version'])
            + '\n## Validation\n\nCanonical release preparation/build and locked dependency dry-run completed. '
              'The ordinary **Fast release checks** runs on this exact branch; '
              'its result is separate from preparation.\n\n'
              'Mark this draft ready and merge through the normal repository rules after the check passes. '
              'Merging starts the existing publisher and subsequent delivery policy. '
              'No source or release protection has been bypassed.\n\n'
            + delivery_line
            + 'High-impact notice assessment: ' + chosen['highImpactAssessment'] + '.\n\n'
            + MARKER + json.dumps(state, sort_keys=True, separators=(',', ':')) + ' -->\n')


def fast_runs(api, chosen, head):
    result = api.call('actions/workflows/' + FAST + '/runs?event=workflow_dispatch&branch='
                      + chosen['branch'] + '&per_page=100')
    return [row for row in result['workflow_runs']
            if row['head_sha'] == head and row['event'] == 'workflow_dispatch'
            and row['path'] == '.github/workflows/' + FAST]


def request(root, directory, event, env, api, *, sleep=time.sleep, allow_deferred_pr=False):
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
    observed_head = None
    attempts = 0
    for attempt in range(4):
        attempts = attempt + 1
        observed_head = matching_ref(api, 'heads', chosen['branch'])
        if observed_head == head or observed_head is not None:
            break
        # Retry only when GitHub REST API has not yet replicated the just-pushed ref (None).
        # Never retry an observed different commit SHA.
        if attempt < 3:
            sleep(2)
    if observed_head != head:
        raise ValueError(
            f'Published branch readback differs after {attempts} attempt(s): '
            f'observed {observed_head!r}, expected {head!r}'
        )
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
                        'and use `maintainer-pr-body.md` from the request-result artifact, '
                        f"or run locally with your `gh` auth: `python scripts/release_request.py open-pr --run-id {chosen['requestRun']}`. "
                        'Its ordinary PR checks start normally; do not repeat preparation.\n\n'
                        f'Exact prepared head: `{head}`. No token or protection was changed.\n')
            if allow_deferred_pr and 'HTTP 403' in str(error):
                deferred = {
                    'status': 'branch-prepared-awaiting-open-pr',
                    'branch': chosen['branch'],
                    'head': head,
                    'tree': prepared['tree'],
                    'version': chosen['version'],
                    'compareUrl': compare,
                    'runId': chosen['requestRun'],
                }
                write(directory / 'request-result.json', deferred)
                return deferred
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


def _drift_allowlist(root):
    repos = list(DRIFT_CORE_REPOS)
    catalog = root / 'amplifier_web/provider_sources.json'
    if catalog.is_file():
        data = json.loads(catalog.read_text(encoding='utf-8'))
        for uri in sorted(data.values()):
            match = re.match(r'^git\+https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?(?:@|#|$)', str(uri))
            if match and match[1] not in repos:
                repos.append(match[1])
    for repo in sorted(_authored_git_pins(root)):
        if repo not in repos:
            repos.append(repo)
    return tuple(repos)


def _authored_git_pins(root):
    """Return {owner/repo: (package_name, 40-char sha)} for immutable commit pins in [project].dependencies."""
    path = root / 'pyproject.toml'
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding='utf-8'))
    pins = {}
    for raw in data.get('project', {}).get('dependencies', ()):
        match = re.match(
            r'^\s*([A-Za-z0-9._-]+)(?:\[[^\]]+\])?\s*@\s*git\+https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?@([a-f0-9]{40})(?:#|$)',
            str(raw),
        )
        if match:
            pins[match[2]] = (match[1], match[3])
    return pins


def _fetch_json_url(url, *, timeout=DRIFT_CALL_TIMEOUT, limit=16 * 1024 * 1024):
    if not url.startswith('https://github.com/microsoft/amplifier-unified/releases/download/'):
        raise ValueError('Refused non-canonical release asset URL during drift inspection')
    with urllib.request.urlopen(url, timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Release manifest exceeded drift inspection size bound')
    return json.loads(raw.decode('utf-8'))


def _extract_repo_revs_from_manifest(manifest):
    revs = {}
    bi = manifest.get('build_inputs') or {}
    for row in bi.get('source_bindings', []):
        url = str(row.get('requirement_url', ''))
        rev = str(row.get('resolved_commit', ''))
        match = re.match(r'^git\+https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?(?:@|#|$)', url)
        if match and re.fullmatch(r'[a-f0-9]{40}', rev):
            revs[match[1]] = rev
    for row in bi.get('wheels', []):
        url = str(row.get('url', ''))
        rev = str(row.get('revision', ''))
        match = re.match(r'^https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?$', url)
        if match and re.fullmatch(r'[a-f0-9]{40}', rev):
            revs.setdefault(match[1], rev)
    return revs


def _frozen_sources_from_plan(api, runtime_version, *, fetch_url=_fetch_json_url, timeout=DRIFT_CALL_TIMEOUT):
    """Best-effort enrichment: follow v<runtime_version>'s delivery plan to its 12KB frozen-sources.json."""
    if not re.fullmatch(r'\d+\.\d+\.\d+', str(runtime_version)):
        return {}
    plan_url = f'https://github.com/{api.repository}/releases/download/v{runtime_version}/release-delivery-plan.json'
    plan_data = fetch_url(plan_url, timeout=timeout)
    row = (plan_data.get('targets') or {}).get('linux-x86_64') or {}
    cand = row.get('nativeCandidate') or {}
    run_id = cand.get('runId')
    if not isinstance(run_id, int) or run_id <= 0:
        return {}
    artifacts = []
    for page in range(1, 5):
        data = api.call(f'actions/runs/{run_id}/artifacts?per_page=100&page={page}')
        batch = data.get('artifacts', []) if isinstance(data, dict) else []
        artifacts.extend(batch)
        if len(batch) < 100:
            break
    matches = [a for a in artifacts if a.get('name') == 'consumer-frozen-sources' and a.get('expired') is False]
    if len(matches) != 1:
        return {}
    raw_zip = run('gh', 'api', f"repos/{api.repository}/actions/artifacts/{matches[0]['id']}/zip", timeout=timeout)
    with tempfile.TemporaryDirectory(prefix='drift-frozen-') as tmp:
        zpath = Path(tmp) / 'frozen.zip'
        zpath.write_bytes(raw_zip)
        with zipfile.ZipFile(zpath) as zf:
            if 'frozen-sources.json' not in zf.namelist():
                return {}
            entries = json.loads(zf.read('frozen-sources.json').decode('utf-8'))
    revs = {}
    for item in entries if isinstance(entries, list) else []:
        uri = str(item.get('uri', ''))
        rev = str(item.get('revision', ''))
        match = re.match(r'^git\+https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?(?:@|#|$)', uri)
        if match and re.fullmatch(r'[a-f0-9]{40}', rev):
            revs[match[1]] = rev
    return revs


def _packaged_runtime_revisions(api, *, fetch_url=_fetch_json_url, timeout=DRIFT_CALL_TIMEOUT):
    """Read current recommended linux-x86_64 packaged runtime revisions, returning (basis, runtime_version, repo_revs)."""
    payload = api.call('contents/channels.json?ref=release-channels')
    if not isinstance(payload, dict) or payload.get('encoding') != 'base64':
        raise ValueError('Could not read release-channels/channels.json')
    catalog = json.loads(base64.b64decode(payload['content']).decode('utf-8'))
    chosen = catalog.get('channels', {}).get('recommended', {}).get('linux-x86_64', {})
    recipe_url = chosen.get('url')
    if not isinstance(recipe_url, str):
        raise ValueError('No recommended linux-x86_64 recipe in channels.json')
    recipe = fetch_url(recipe_url, timeout=timeout)
    manifest_url = recipe.get('manifest', {}).get('url')
    runtime_name = str(recipe.get('runtime', {}).get('url', '')).rsplit('/', 1)[-1]
    if not isinstance(manifest_url, str):
        raise ValueError('Recommended recipe has no manifest URL')
    manifest = fetch_url(manifest_url, timeout=timeout)
    revs = _extract_repo_revs_from_manifest(manifest)
    rt_ver_match = re.search(r'amplifier-runtime-(\d+\.\d+\.\d+)-', runtime_name)
    rt_ver = rt_ver_match[1] if rt_ver_match else recipe.get('version', '')
    try:
        for repo, sha_val in _frozen_sources_from_plan(api, rt_ver, fetch_url=fetch_url, timeout=timeout).items():
            revs.setdefault(repo, sha_val)
    except (ValueError, KeyError, OSError, subprocess.TimeoutExpired, urllib.error.URLError, json.JSONDecodeError):
        pass
    return 'packaged-runtime', runtime_name or recipe.get('version', 'unknown'), revs


def _upstream_main_sha(repo, *, timeout=DRIFT_CALL_TIMEOUT):
    if not re.fullmatch(r'microsoft/[\w.-]+', repo):
        raise ValueError(f'Repository outside drift allowlist: {repo}')
    raw = run('gh', 'api', f'repos/{repo}/git/ref/heads/main', timeout=timeout)
    data = json.loads(raw)
    sha_val = str((data.get('object') or {}).get('sha', ''))
    if not re.fullmatch(r'[a-f0-9]{40}', sha_val):
        raise ValueError(f'Unexpected main SHA for {repo}')
    return sha_val


def drift(root, directory, api, *, delivery_mode='auto-retain-runtime',
          fetch_url=_fetch_json_url, fetch_main=_upstream_main_sha,
          deadline=DRIFT_OVERALL_DEADLINE, summary_path=None):
    """Collect a bounded, read-only advisory report comparing packaged runtime & pins against upstream main."""
    started = time.monotonic()
    repos = _drift_allowlist(root)
    pins = _authored_git_pins(root)
    packaged = {}
    runtime_label = 'unavailable'
    basis = 'declared-fallback'
    basis_error = None
    try:
        basis, runtime_label, packaged = _packaged_runtime_revisions(api, fetch_url=fetch_url, timeout=DRIFT_CALL_TIMEOUT)
    except (ValueError, KeyError, OSError, TypeError, AttributeError, zipfile.BadZipFile,
            subprocess.TimeoutExpired, urllib.error.URLError, json.JSONDecodeError) as exc:
        basis_error = str(exc)

    loop_started = time.monotonic()
    rows = []
    timed_out = False
    for repo in repos:
        remaining = deadline - (time.monotonic() - loop_started)
        if remaining <= 0.5:
            timed_out = True
            upstream = None
        else:
            try:
                upstream = fetch_main(repo, timeout=min(DRIFT_CALL_TIMEOUT, max(1, int(remaining))))
            except (ValueError, KeyError, OSError, TypeError, AttributeError,
                    subprocess.TimeoutExpired, json.JSONDecodeError):
                upstream = None
        pkg_sha = packaged.get(repo)
        pin_info = pins.get(repo)
        pin_sha = pin_info[1] if pin_info else None
        pin_pkg = pin_info[0] if pin_info else None
        if upstream is None:
            status = 'unavailable'
        elif pin_sha and pin_sha != upstream:
            status = 'pin-behind'
        elif pkg_sha and pkg_sha != upstream:
            status = 'behind'
        elif pkg_sha and pkg_sha == upstream:
            status = 'current'
        else:
            status = 'unpacked'
        rows.append({
            'repository': repo,
            'packagedSha': pkg_sha,
            'upstreamMainSha': upstream,
            'pinPackage': pin_pkg,
            'pinSha': pin_sha,
            'status': status,
        })

    behind = [r for r in rows if r['status'] in ('behind', 'pin-behind')]
    pin_behind = [r for r in rows if r['status'] == 'pin-behind']
    report = {
        'schemaVersion': 1,
        'advisory': True,
        'basis': basis,
        'basisError': basis_error,
        'runtimeLabel': runtime_label,
        'deliveryMode': delivery_mode,
        'timedOut': timed_out,
        'behindCount': len(behind),
        'pinBehindCount': len(pin_behind),
        'repositories': rows,
    }
    directory.mkdir(parents=True, exist_ok=True)
    write(directory / 'upstream-drift.json', report)

    heading = ('Packaged runtime vs. upstream `main`'
               if basis == 'packaged-runtime'
               else 'Declared sources vs. upstream `main` (packaged runtime inventory unavailable)')
    lines = [f'## Advisory: {heading}\n']
    if basis == 'packaged-runtime':
        lines.append(f'Current recommended Linux runtime: `{runtime_label}` | Selected `delivery_mode`: `{delivery_mode}`.\n')
    else:
        lines.append(f'Could not inspect recommended packaged runtime (`{basis_error}`); showing authored pin checks only.\n')
    if pin_behind:
        names = ', '.join(f"`{r['pinPackage']}` ({r['pinSha'][:12]} vs `{r['upstreamMainSha'][:12]}`)" for r in pin_behind)
        lines.append(f'> **Pin alert:** Authored commit pins in `pyproject.toml` lag upstream `main`: {names}. '
                     'Bump both `pyproject.toml` and `amplifier_web/runtime_deps/pyproject.toml` before running a runtime refresh.\n')
    if behind and delivery_mode == 'auto-retain-runtime':
        lines.append(f'> **Heads-up:** `{len(behind)}` tracked upstream repositories are ahead of the currently promoted runtime. '
                     'With `delivery_mode=auto-retain-runtime`, this release will reuse the existing runtime; '
                     'choose `delivery_mode=defer-for-runtime-refresh` if these upstream changes should ship in this release.\n')
    lines.append('| Repository | Packaged / Pin | Upstream `main` | Status |')
    lines.append('| --- | --- | --- | --- |')
    for row in rows:
        left = f"`{row['packagedSha'][:12]}`" if row['packagedSha'] else '—'
        if row['pinSha']:
            left = f"{left} (pin `{row['pinSha'][:12]}`)"
        right = f"`{row['upstreamMainSha'][:12]}`" if row['upstreamMainSha'] else 'unavailable'
        lines.append(f"| `{row['repository']}` | {left} | {right} | `{row['status']}` |")
    if timed_out:
        lines.append('\n_Drift check reached its overall deadline; remaining repositories are marked `unavailable`._')
    summary_text = '\n'.join(lines) + '\n\n'
    target_summary = summary_path if summary_path is not None else os.environ.get('GITHUB_STEP_SUMMARY')
    if target_summary:
        with open(target_summary, 'a', encoding='utf-8') as stream:
            stream.write(summary_text)
    return report


def _download_result_artifact(repository, run_id, attempt, destination):
    """Download and safely extract release-request-result-<attempt> into destination."""
    expected_name = f'release-request-result-{attempt}'
    artifacts = []
    for page in range(1, 11):
        data = json.loads(run('gh', 'api', f'repos/{repository}/actions/runs/{run_id}/artifacts?per_page=100&page={page}'))
        batch = data.get('artifacts', []) if isinstance(data, dict) else []
        artifacts.extend(batch)
        if len(batch) < 100:
            break
    matches = [row for row in artifacts if row.get('name') == expected_name and row.get('expired') is False]
    if len(matches) != 1:
        raise ValueError(f'Expected one non-expired {expected_name} artifact on run {run_id}, found {len(matches)}')
    art_id = matches[0]['id']
    archive_path = destination / 'artifact.zip'
    raw = run('gh', 'api', f'repos/{repository}/actions/artifacts/{art_id}/zip')
    archive_path.write_bytes(raw)
    extracted = destination / 'extracted'
    extracted.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path) as zf:
        for info in zf.infolist():
            member = PurePosixPath(info.filename)
            if member.is_absolute() or '..' in member.parts:
                raise ValueError(f'Refused unsafe artifact entry: {info.filename}')
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f'Refused symlink artifact entry: {info.filename}')
        zf.extractall(extracted)
    return extracted


def open_pr(run_id, *, repository='microsoft/amplifier-unified', attempt=None,
            api=None, artifact_loader=_download_result_artifact):
    """Standalone maintainer helper: create the draft release PR from a retained release-request artifact."""
    if not re.fullmatch(r'[1-9][0-9]*', str(run_id)):
        raise ValueError('Expected a positive numeric release-request run ID')
    if attempt is not None and not re.fullmatch(r'[1-9][0-9]*', str(attempt)):
        raise ValueError('Expected a positive numeric run attempt')
    api = api or GitHub(repository)
    endpoint = f'actions/runs/{run_id}/attempts/{attempt}' if attempt is not None else f'actions/runs/{run_id}'
    run_info = api.call(endpoint)
    if (str(run_info.get('id')) != str(run_id)
            or run_info.get('event') != 'workflow_dispatch'
            or run_info.get('path') != '.github/workflows/release-request.yml'
            or run_info.get('head_branch') != 'main'):
        raise ValueError('Selected run is not a main-branch release-request.yml dispatch')
    resolved_attempt = int(run_info['run_attempt'])
    if attempt is not None and resolved_attempt != int(attempt):
        raise ValueError('Run attempt does not match the selected attempt')

    with tempfile.TemporaryDirectory(prefix='release-open-pr-') as tmp:
        folder = artifact_loader(repository, int(run_id), resolved_attempt, Path(tmp))
        for required in ('pr-creation-failure.json', 'branch-result.json', 'plan.json', 'maintainer-pr-body.md'):
            if not (folder / required).is_file():
                raise ValueError(f'Retained artifact is missing {required}; inspect run {run_id} before opening a PR')
        failure = json.loads((folder / 'pr-creation-failure.json').read_text(encoding='utf-8'))
        branch_res = json.loads((folder / 'branch-result.json').read_text(encoding='utf-8'))
        chosen = json.loads((folder / 'plan.json').read_text(encoding='utf-8'))
        body = (folder / 'maintainer-pr-body.md').read_text(encoding='utf-8')

    expected_branch = f'codex/release-request-{run_id}'
    head = branch_res.get('head')
    base = branch_res.get('base')
    tree = branch_res.get('tree')
    if (branch_res.get('branch') != expected_branch or failure.get('branch') != expected_branch
            or chosen.get('branch') != expected_branch or failure.get('head') != head
            or chosen.get('base') != base or str(chosen.get('requestRun')) != str(run_id)
            or chosen.get('repository') != repository
            or (run_info.get('head_sha') and base != run_info.get('head_sha'))):
        raise ValueError('Retained release-request artifacts disagree on branch, head, base, repository, or run ID')
    marker = pr_state({'body': body})
    if (str(marker.get('run')) != str(run_id) or marker.get('head') != head
            or marker.get('base') != base or marker.get('tree') != tree
            or marker.get('inputSha256') != chosen.get('inputSha256')):
        raise ValueError('Retained maintainer-pr-body.md marker does not match branch-result.json')

    remote_head = matching_ref(api, 'heads', expected_branch)
    if remote_head != head:
        raise ValueError(f'Remote branch {expected_branch} ({remote_head}) differs from retained head ({head})')
    commit = api.call(f'git/commits/{head}')
    parents = [p.get('sha') for p in commit.get('parents', [])]
    if parents != [base] or (commit.get('tree') or {}).get('sha') != tree:
        raise ValueError('Remote release commit parent or tree differs from retained request provenance')

    owner = repository.split('/', 1)[0]
    existing = api.pages(f'pulls?state=all&head={owner}:{expected_branch}')
    if len(existing) > 1:
        raise ValueError('Multiple PRs claim this release request branch')
    if existing:
        pr = existing[0]
        old = pr_state(pr)
        expected_state = {k: v for k, v in marker.items() if k != 'fastDispatchRequested'}
        observed_state = {k: v for k, v in old.items() if k != 'fastDispatchRequested'}
        if observed_state != expected_state or pr['head']['sha'] != head or pr['base']['ref'] != 'main':
            raise ValueError('Existing PR identity differs from this retained release request')
        status = 'existing-closed-request' if pr['state'] != 'open' else 'existing-pr'
        return {'status': status, 'pr': pr['html_url'], 'number': pr['number'],
                'state': pr['state'], 'head': head, 'version': chosen['version']}

    require_available(api, expected_branch, chosen['version'])
    pr = api.call('pulls', method='POST', value={
        'title': f"Release {chosen['version']}: {chosen['notes']['title']}",
        'head': expected_branch, 'base': 'main', 'draft': True, 'body': body,
    })
    if pr['head']['sha'] != head or pr['base']['ref'] != 'main':
        raise ValueError('Created PR head or base differs from the retained release branch')
    return {'status': 'draft-pr-created', 'pr': pr['html_url'], 'number': pr['number'],
            'head': head, 'version': chosen['version'], 'branch': expected_branch}


def _dispatch_release_request(repository, *, version, notes, delivery_mode, notice_assessment, notices):
    cmd = [
        'gh', 'workflow', 'run', 'release-request.yml',
        '--repo', repository, '--ref', 'main',
        '-f', f'version={version}',
        '-f', f'notes={notes}',
        '-f', f'notice_assessment={notice_assessment}',
        '-f', f'delivery_mode={delivery_mode}',
    ]
    if notices:
        cmd.extend(['-f', f'notices={notices}'])
    run(*cmd)


def cut(*, version='patch', notes, delivery_mode='auto-retain-runtime',
        notice_assessment='none', notices='', repository='microsoft/amplifier-unified',
        api=None, dispatch_fn=_dispatch_release_request, open_pr_fn=open_pr,
        sleep=time.sleep, timeout=15 * 60, poll=5):
    """Dispatch release-request.yml on main, wait for completion, and open the draft PR with local gh auth."""
    if not isinstance(notes, str) or not notes.strip():
        raise ValueError('Release notes text must be non-empty')
    if delivery_mode not in ('auto-retain-runtime', 'defer-for-runtime-refresh'):
        raise ValueError(f'Unsupported delivery_mode: {delivery_mode!r}')
    if notice_assessment not in ('none', 'structured-entry'):
        raise ValueError(f'Unsupported notice_assessment: {notice_assessment!r}')
    api = api or GitHub(repository)
    runs_path = 'actions/workflows/release-request.yml/runs?event=workflow_dispatch&branch=main&per_page=10'
    existing_runs = api.call(runs_path).get('workflow_runs') or []
    before_id = max((int(row['id']) for row in existing_runs if row.get('id')), default=0)

    dispatch_fn(
        repository,
        version=version,
        notes=notes,
        delivery_mode=delivery_mode,
        notice_assessment=notice_assessment,
        notices=notices,
    )

    deadline = time.monotonic() + max(1.0, timeout)
    run_info = None
    while time.monotonic() < deadline:
        candidates = [
            row for row in (api.call(runs_path).get('workflow_runs') or [])
            if int(row.get('id') or 0) > before_id
        ]
        if candidates:
            run_info = min(candidates, key=lambda row: int(row['id']))
            break
        sleep(min(poll, max(0.0, deadline - time.monotonic())))
    if run_info is None:
        raise ValueError('Dispatched release-request.yml run did not appear before timeout')

    run_id = int(run_info['id'])
    while run_info.get('status') != 'completed':
        if time.monotonic() >= deadline:
            raise ValueError(f'Timed out waiting for release-request.yml run {run_id} ({run_info.get("html_url")})')
        sleep(min(poll, max(0.0, deadline - time.monotonic())))
        run_info = api.call(f'actions/runs/{run_id}')

    if run_info.get('conclusion') != 'success':
        raise ValueError(
            f'release-request.yml run {run_id} ended with conclusion={run_info.get("conclusion")!r} '
            f'({run_info.get("html_url")}); inspect the run before retrying'
        )

    owner = repository.split('/', 1)[0]
    branch = f'codex/release-request-{run_id}'
    existing_prs = api.pages(f'pulls?state=all&head={owner}:{branch}')
    if existing_prs:
        pr = existing_prs[0]
        return {
            'status': 'draft-pr-created' if pr.get('state') == 'open' else 'existing-closed-request',
            'pr': pr['html_url'],
            'number': pr['number'],
            'branch': branch,
            'head': pr['head']['sha'],
            'runId': run_id,
            'runUrl': run_info.get('html_url'),
        }

    opened = open_pr_fn(run_id, repository=repository, attempt=int(run_info.get('run_attempt') or 1), api=api)
    return {**opened, 'runId': run_id, 'runUrl': run_info.get('html_url')}


def _fetch_repo_pyproject(api, revision):
    if not re.fullmatch(r'[a-f0-9]{40}', str(revision)):
        raise ValueError(f'Invalid promoted source revision: {revision!r}')
    payload = api.call(f'contents/pyproject.toml?ref={revision}')
    if not isinstance(payload, dict) or payload.get('encoding') != 'base64' or not isinstance(payload.get('content'), str):
        raise ValueError(f'Could not read pyproject.toml at promoted revision {revision}')
    return base64.b64decode(payload['content']).decode('utf-8')


def _read_public_with_retry(url, *, limit, read, sleep=time.sleep, attempts=3):
    last_error = None
    for attempt in range(attempts):
        try:
            return read(url, limit=limit)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt + 1 < attempts:
                sleep(attempt + 1)
    raise ValueError(f'Could not verify promoted runtime asset {url}: {last_error}') from last_error


def _write_step_summary(markdown_text):
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with Path(summary).open('a', encoding='utf-8') as stream:
            stream.write(markdown_text.rstrip() + '\n')


def check_runtime_contract(root, api, *, delivery_mode='auto-retain-runtime',
                           read=None, fetch_pyproject=None, sleep=time.sleep):
    """Fail fast before release preparation if auto-retain-runtime cannot reuse promoted runtimes."""
    if delivery_mode == 'defer-for-runtime-refresh':
        return {'status': 'skipped-deferred', 'deliveryMode': delivery_mode}
    from amplifier_web import consumer_bundles as bundles
    from amplifier_web import consumer_composition as composition
    from scripts.consumer_release_handoff import delivery_policy
    from scripts.release_delivery import channels, read_asset, retention_basis

    payload = api.call('contents/channels.json?ref=release-channels')
    if not isinstance(payload, dict) or payload.get('encoding') != 'base64' or not isinstance(payload.get('content'), str):
        raise ValueError('Could not read release-channels/channels.json to verify runtime contract compatibility')
    raw_catalog = base64.b64decode(payload['content'])
    listing = channels.catalog(channels.decode(raw_catalog))
    declared_targets, independent = delivery_policy(root)
    basis_channel, basis_entries = retention_basis(listing)
    if independent and set(basis_entries) != set(declared_targets):
        missing = sorted(set(declared_targets) - set(basis_entries))
        extra = sorted(set(basis_entries) - set(declared_targets))
        raise ValueError(
            f'{basis_channel.capitalize()} channel targets differ from declared targets (missing={missing}, extra={extra}); '
            'cannot safely auto-retain promoted runtimes.'
        )
    if not basis_entries:
        raise ValueError(f'{basis_channel.capitalize()} channel has no promoted runtimes to retain.')

    base_read = read or channels.read_public
    retrying_read = lambda url, *, limit: _read_public_with_retry(url, limit=limit, read=base_read, sleep=sleep)
    candidate_contract = release.source_runtime_contract(root)
    read_py = fetch_pyproject or (lambda rev: _fetch_repo_pyproject(api, rev))
    promoted_pyprojects = {}
    checked_targets = {}
    for target in sorted(basis_entries):
        chosen = basis_entries[target]
        recipe = composition.validate_recipe(
            channels.decode(read_asset(chosen, read=retrying_read)),
            target=target,
        )
        manifest = channels.decode(
            read_asset(recipe['manifest'], limit=bundles.MAX_MANIFEST_BYTES, read=retrying_read),
            limit=bundles.MAX_MANIFEST_BYTES,
        )
        if (manifest.get('version') != recipe['version']
                or manifest.get('source') != recipe['revision']
                or manifest.get('target') != target):
            raise ValueError(f'Promoted {target} manifest identity differs from its verified recipe')
        promoted_source = manifest.get('source')
        if not promoted_source:
            raise ValueError(f'Promoted {target} manifest is missing its source revision')
        if promoted_source not in promoted_pyprojects:
            promoted_pyprojects[promoted_source] = read_py(promoted_source)
        promoted_contract = release.manifest_runtime_contract(
            manifest, pyproject_text=promoted_pyprojects[promoted_source], target=target,
        )
        mismatches = release.runtime_contract_mismatches(candidate_contract, promoted_contract)
        if mismatches:
            joined = ', '.join(mismatches)
            message = (
                f'Application runtime contract changed relative to promoted {target} runtime '
                f'({recipe["version"]}): {joined}. Re-run release-request.yml with '
                'delivery_mode=defer-for-runtime-refresh so fresh native runtimes are built '
                'instead of failing during delivery (or wait for an in-flight deferred runtime '
                'refresh to promote first).'
            )
            _write_step_summary(f'### Retained runtime contract mismatch\n\n{message}\n')
            raise ValueError(message)
        checked_targets[target] = recipe['version']
    return {'status': 'compatible', 'deliveryMode': delivery_mode, 'basisChannel': basis_channel, 'targets': checked_targets}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan', 'check-runtime-contract', 'drift', 'seal', 'request', 'open-pr', 'cut'])
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--run-id', help='Release-request workflow run ID (open-pr only)')
    parser.add_argument('--attempt', type=int, help='Exact workflow run attempt (open-pr only)')
    parser.add_argument('--repository', default='microsoft/amplifier-unified', help='GitHub owner/repo (open-pr / cut)')
    parser.add_argument('--allow-deferred-pr', action='store_true',
                        help='Return green branch-prepared-awaiting-open-pr when Actions PR creation is policy-blocked (HTTP 403)')
    parser.add_argument('--version', default='patch', help='Version bump or explicit X.Y.Z (cut only)')
    parser.add_argument('--notes', default='', help='Inline release notes text (cut only)')
    parser.add_argument('--notes-file', type=Path, help='UTF-8 release notes file (cut only)')
    parser.add_argument('--delivery-mode', default='auto-retain-runtime',
                        choices=['auto-retain-runtime', 'defer-for-runtime-refresh'],
                        help='Delivery mode for release-request.yml (cut only)')
    parser.add_argument('--notice-assessment', default='none', choices=['none', 'structured-entry'],
                        help='Notice assessment for release-request.yml (cut only)')
    parser.add_argument('--notices', default='', help='High-impact notice JSON array (cut only)')
    args = parser.parse_args()
    root = Path.cwd()
    if args.command == 'open-pr':
        if not args.run_id:
            parser.error('open-pr requires --run-id')
        try:
            result = open_pr(args.run_id, repository=args.repository, attempt=args.attempt)
        except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
            parser.exit(1, f'Release open-pr stopped: {error}\n')
        print(json.dumps(result))
        return

    if args.command == 'cut':
        notes_text = args.notes_file.read_text(encoding='utf-8') if args.notes_file else args.notes
        if not notes_text.strip():
            parser.error('cut requires --notes-file or non-empty --notes')
        try:
            result = cut(
                version=args.version,
                notes=notes_text,
                delivery_mode=args.delivery_mode,
                notice_assessment=args.notice_assessment,
                notices=args.notices,
                repository=args.repository,
            )
        except (ValueError, KeyError, OSError, subprocess.TimeoutExpired) as error:
            parser.exit(1, f'Release cut stopped: {error}\n')
        print(json.dumps(result))
        return

    if not args.directory:
        parser.error(f'{args.command} requires --directory')
    directory = args.directory
    directory.mkdir(parents=True, exist_ok=True)
    try:
        if args.command == 'seal':
            result = seal(root, directory)
        elif args.command == 'check-runtime-contract':
            env = os.environ
            api = GitHub(env.get('GITHUB_REPOSITORY', args.repository))
            delivery_mode = 'auto-retain-runtime'
            plan_path = directory / 'plan.json'
            if plan_path.is_file():
                delivery_mode = json.loads(plan_path.read_text(encoding='utf-8')).get('deliveryMode', delivery_mode)
            result = check_runtime_contract(root, api, delivery_mode=delivery_mode)
        elif args.command == 'drift':
            env = os.environ
            api = GitHub(env.get('GITHUB_REPOSITORY', args.repository))
            delivery_mode = 'auto-retain-runtime'
            plan_path = directory / 'plan.json'
            if plan_path.is_file():
                delivery_mode = json.loads(plan_path.read_text(encoding='utf-8')).get('deliveryMode', delivery_mode)
            result = drift(root, directory, api, delivery_mode=delivery_mode)
        else:
            env = os.environ
            event = json.loads(Path(env['GITHUB_EVENT_PATH']).read_text())
            api = GitHub(env['GITHUB_REPOSITORY'])
            if args.command == 'plan':
                result = plan(root, event, env, api)
                write(directory / 'plan.json', result)
                write(directory / 'notes.json', result['notes'])
                with open(env['GITHUB_OUTPUT'], 'a') as output:
                    output.write(f"version={result['version']}\nbase={result['base']}\ndelivery_mode={result['deliveryMode']}\n")
            else:
                result = request(root, directory, event, env, api, allow_deferred_pr=args.allow_deferred_pr)
                if result.get('status') != 'branch-prepared-awaiting-open-pr':
                    with open(env['GITHUB_STEP_SUMMARY'], 'a') as summary:
                        summary.write(f"Release request: {result['pr']}\n\nHead: `{result['head']}`\n\n"
                                      'Inspect the ordinary Fast result, mark the draft ready, and merge '
                                      'through existing repository rules. Publication follows the merge.\n')
                        for check in result.get('checks', []):
                            summary.write(f"\n- [Fast run {check['id']}]({check['html_url']}): {check['status']} / {check['conclusion'] or 'pending'}\n")
        print(json.dumps(result))
    except (ValueError, KeyError, OSError, TypeError, AttributeError, zipfile.BadZipFile, subprocess.TimeoutExpired) as error:
        if args.command != 'drift':
            write(directory / 'failure.json', {'stage': args.command, 'error': str(error)})
        parser.exit(1, f'Release request stopped: {error}\n')


if __name__ == '__main__':
    main()
