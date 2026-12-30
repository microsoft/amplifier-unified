"""Deliver one published application using compatible, already public runtimes.

GitHub runs this owner, never a maintainer's computer. The immutable plan fixes
the source, runtime inputs and sequence before parallel work. Existing package,
smoke and channel owners retain their checks; this module only connects them.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from amplifier_web import consumer_bundles as bundles, consumer_composition as composition
from amplifier_web import release_channels as channels
from scripts import post_release_checks as checks
from scripts import promote_release_channel as promotion
from scripts import smoke_composed_release as smoke_owner

REPOSITORY = checks.REPOSITORY
MACOS_SIGNING_REPOSITORY = 'microsoft/amplifier-client-macos'
PLAN = 'release-delivery-plan.json'
BRANCH = 'release-channels'
# A plan joins every target's metadata and the verified sequence inventory.
# It uses the same composite-document bound as manifests, not the smaller
# single catalog/recipe bound. Individual inputs retain their own limits.
MAX_PLAN_BYTES = bundles.MAX_MANIFEST_BYTES
NATIVE_PRODUCERS = {
    'darwin-aarch64': (MACOS_SIGNING_REPOSITORY, '.github/workflows/signed-host-candidate.yml',
                       'amplifier-unified-signed-host-darwin-aarch64'),
    'darwin-x86_64': (MACOS_SIGNING_REPOSITORY, '.github/workflows/signed-host-candidate.yml',
                      'amplifier-unified-signed-host-darwin-x86_64'),
    'linux-aarch64': (REPOSITORY, '.github/workflows/consumer-host-candidates.yml', 'consumer-host-linux-aarch64'),
    'linux-x86_64': (REPOSITORY, '.github/workflows/consumer-host-candidates.yml', 'consumer-host-linux-x86_64'),
    'windows-aarch64': (REPOSITORY, '.github/workflows/consumer-host-candidates.yml', 'consumer-host-windows-aarch64'),
    'windows-x86_64': (REPOSITORY, '.github/workflows/consumer-host-candidates.yml', 'consumer-host-windows-x86_64'),
}
RUNTIME_POLICIES = {'retain-compatible-recommended', 'selected-native-candidates'}
DEFAULT_PROMOTION_CHANNELS = ('experimental',)
RETENTION_BASIS_CHANNELS = ('experimental', 'recommended')
STAGED_PROMOTION_WORKFLOW = '.github/workflows/promote-release-channels.yml'


def parse_channels(value=None, *, allow_default=True):
    """Parse target promotion channels strictly; empty/None defaults to experimental when allow_default is True."""
    if value is None:
        if allow_default:
            return DEFAULT_PROMOTION_CHANNELS
        raise ValueError('Select at least one release channel to promote.')
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            if allow_default:
                return DEFAULT_PROMOTION_CHANNELS
            raise ValueError('Select at least one release channel to promote.')
        items = [part.strip() for part in raw.split(',')]
    else:
        items = list(value)
    if not items:
        raise ValueError('Select at least one release channel to promote.')
    parsed = []
    for item in items:
        chosen = channels.channel(item)
        if chosen in parsed:
            raise ValueError('Duplicate release channel selection: ' + chosen)
        parsed.append(chosen)
    return tuple(parsed)


def retention_basis(listing):
    """Select the channel supplying retained runtimes: experimental first, falling back to recommended."""
    catalog = channels.catalog(listing)
    for name in RETENTION_BASIS_CHANNELS:
        entries = catalog['channels'].get(name) or {}
        if entries:
            return name, entries
    return RETENTION_BASIS_CHANNELS[0], {}


def encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as stream:
        stream.write(encoded(value))


def read_json(path):
    return channels.decode(Path(path).read_bytes(), limit=bundles.MAX_MANIFEST_BYTES)


def git_head(root):
    return subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()


def trusted_tools(root=ROOT):
    """Keep recovery tools on the accepted workflow source, not the old app."""
    revision = os.environ.get('GITHUB_SHA')
    if (os.environ.get('GITHUB_REPOSITORY') != REPOSITORY
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'
            or not re.fullmatch(r'[a-f0-9]{40}', str(revision)) or git_head(root) != revision):
        raise ValueError('Delivery tooling must be the exact canonical main workflow checkout.')
    return revision


def identity(repository, event_name, ref, event):
    run = checks.resolve_publication(repository, event_name, ref, event)
    result = {'publisher': {'id': run['id'], 'attempt': run['run_attempt']},
              'publicationStatus': run['publication_status']}
    if run['publication_status'] != 'published':
        return result
    candidate = checks.load_candidate(repository, run)
    tag = 'v' + checks.stable_version(candidate.get('version'))
    published = checks.gh('release', 'view', tag, '--repo', repository, '--json', checks.RELEASE_FIELDS)
    return {**result, **checks.resolve_candidate(candidate, published, checks.published_revision(repository, tag))}


def check_identity(value):
    if not isinstance(value, dict) or value.get('publicationStatus') != 'published':
        raise ValueError('Delivery requires an actually published successful application.')
    composition._identity(value.get('version'), value.get('revision'))
    if value.get('tag') != 'v' + value['version']:
        raise ValueError('Delivery tag differs from the application.')
    publisher = value.get('publisher', {})
    if set(publisher) != {'id', 'attempt'}:
        raise ValueError('Delivery requires an exact publisher attempt.')
    for field in publisher.values():
        checks.positive_id(field)
    return value


def asset(row):
    checksum = row.get('digest', '')
    if (row.get('state') != 'uploaded' or not isinstance(checksum, str)
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', checksum)):
        raise ValueError('Published release asset has no confirmed SHA256.')
    return composition.validate_artifact({'url': row.get('browser_download_url'),
        'sha256': checksum[7:], 'size': row.get('size')})


def inventory(tag):
    record = checks.gh('api', f'repos/{REPOSITORY}/releases/tags/{tag}')
    if (record.get('tag_name') != tag or record.get('draft') is not False
            or record.get('prerelease') is not False):
        raise ValueError('The application release is not publicly available.')
    pages = checks.gh('api', '--paginate', '--slurp',
        f'repos/{REPOSITORY}/releases/{checks.positive_id(record["id"])}/assets?per_page=100')
    rows = [row for page in pages for row in page]
    if len({row['name'] for row in rows}) != len(rows):
        raise ValueError('The release contains ambiguous asset names.')
    return {row['name']: row for row in rows}


def read_asset(item, *, limit=channels.MAX_METADATA, read=channels.read_public):
    item = composition.validate_artifact(item)
    if item['size'] > limit:
        raise ValueError('Selected release metadata exceeds its bound.')
    raw = read(item['url'], limit=limit)
    if len(raw) != item['size'] or digest(raw) != item['sha256']:
        raise ValueError('Public metadata differs from its selected bytes.')
    return raw


def catalog_snapshot():
    commit = checks.gh('api', f'repos/{REPOSITORY}/git/ref/heads/{BRANCH}')['object']['sha']
    if not re.fullmatch(r'[a-f0-9]{40}', commit):
        raise ValueError('Channel branch has no exact Git identity.')
    record = checks.gh('api', f'repos/{REPOSITORY}/contents/channels.json?ref={commit}')
    raw = base64.b64decode(record['content'], validate=False)
    listing = channels.catalog(channels.decode(raw))
    public = channels.read_public(channels.CATALOG_URL)
    if public != raw:
        raise ValueError('The ordinary public channel listing has not reached its Git commit; retry after propagation.')
    return {'commit': commit, 'sha256': digest(raw), 'catalog': listing}


def _recipe_key(item, target):
    item = composition.validate_artifact(item)
    return target, item['url'], item['sha256'], item['size']


def published_sequences(*, api=checks.gh, read=channels.read_public, recipes=None):
    """Include unpromoted immutable recipes, not only today's channel pointers.

    V2's canonical filename contains its sequence. Verify the highest named
    candidates and every older V1 recipe, whose filename predates that field.
    The bounded official listing makes this metadata-only, even as ZIPs grow.
    """
    rows, maximum, verify = [], 0, []
    pattern = re.compile(r'amplifier-release-(\d+\.\d+\.\d+)-'
                         r'((?:darwin|linux|windows)-(?:aarch64|x86_64))(?:-([1-9][0-9]*))?\.json')
    for number in range(1, 101):
        releases = api('api', f'repos/{REPOSITORY}/releases?per_page=100&page={number}')
        if not isinstance(releases, list) or len(releases) > 100:
            raise ValueError('Invalid published release inventory.')
        for release in releases:
            if release.get('draft') or release.get('prerelease') or not re.fullmatch(r'v\d+\.\d+\.\d+', str(release.get('tag_name'))):
                continue
            assets = release.get('assets')
            if not isinstance(assets, list):
                raise ValueError('Published release has no asset inventory.')
            if len(assets) >= 100:
                pages = api('api', '--paginate', '--slurp',
                    f'repos/{REPOSITORY}/releases/{checks.positive_id(release["id"])}/assets?per_page=100')
                if len(pages) > 20:
                    raise ValueError('Published recipe inventory exceeds its supported bound.')
                assets = [row for page in pages for row in page]
            for row in assets:
                name = row.get('name', '')
                if not name.startswith('amplifier-release-'):
                    continue
                match = pattern.fullmatch(name)
                if match is None or release['tag_name'] != 'v' + match[1]:
                    raise ValueError('Published recipe has a noncanonical sequence name.')
                item = asset(row)
                rows.append(item)
                sequence = int(match[3]) if match[3] is not None else None
                if sequence is None:
                    verify.append((item, match[2], name, None))
                elif sequence >= maximum:
                    if sequence > maximum:
                        verify = [item for item in verify if item[3] is None]
                        maximum = sequence
                    verify.append((item, match[2], name, sequence))
        if len(releases) < 100:
            break
    else:
        raise ValueError('Release inventory exceeds its bounded sequence scan; no sequence was allocated.')
    from concurrent.futures import ThreadPoolExecutor

    def verify_one(entry):
        item, target, name, named_sequence = entry
        recipe = composition.validate_recipe(channels.decode(read_asset(item, read=read)), target=target)
        if composition.recipe_name(recipe) != name or (named_sequence is not None and recipe['sequence'] != named_sequence):
            raise ValueError('Published recipe sequence differs from its immutable name.')
        return item, target, recipe

    evidence = []
    if len(verify) > 1:
        with ThreadPoolExecutor(max_workers=min(16, len(verify))) as pool:
            verified_rows = list(pool.map(verify_one, verify))
    else:
        verified_rows = [verify_one(entry) for entry in verify]
    for item, target, recipe in verified_rows:
        key = _recipe_key(item, target)
        if recipes is not None and key in recipes:
            # Retain only this invocation's selected channel recipes, not every
            # historical body needed to establish the sequence ceiling.
            recipes[key] = recipe
        maximum = max(maximum, recipe['sequence'])
        evidence.append({'artifact': item, 'sequence': recipe['sequence']})
    return {'maximum': maximum, 'recipeCount': len(rows),
            'inventorySha256': digest(encoded(sorted(rows, key=lambda row: row['url']))), 'verified': evidence}


def _artifacts_api(*args):
    token = os.environ.get('ARTIFACTS_READ_TOKEN') or os.environ.get('GH_TOKEN')
    env = {**os.environ, 'GH_TOKEN': token} if token else None
    result = subprocess.run(['gh', *args], capture_output=True, text=True, env=env)
    if result.returncode:
        raise RuntimeError(f'GitHub API failed ({args[0]} {args[1]}): {result.stderr.strip()}')
    return json.loads(result.stdout)


def parse_native_candidates(text, *, targets=None):
    """Parse optional workflow_dispatch native_candidates JSON strictly."""
    if not text or not str(text).strip():
        return {}
    raw = str(text).encode()
    if len(raw) > channels.MAX_METADATA:
        raise ValueError('Native candidate selection exceeds its metadata bound.')
    value = channels.decode(raw)
    if not isinstance(value, dict) or not value:
        raise ValueError('Native candidate selection must be a non-empty JSON object keyed by target.')
    allowed = set(NATIVE_PRODUCERS) if targets is None else set(targets)
    parsed = {}
    for target, row in value.items():
        if target not in NATIVE_PRODUCERS or target not in allowed:
            raise ValueError('Unsupported native candidate target: ' + str(target))
        if not isinstance(row, dict) or not set(row) <= {'run_id', 'attempt', 'repository', 'artifact'}:
            raise ValueError('Invalid native candidate specification for ' + target)
        expected_repo, expected_workflow, expected_artifact = NATIVE_PRODUCERS[target]
        repo = row.get('repository', expected_repo)
        artifact = row.get('artifact', expected_artifact)
        if repo != expected_repo:
            raise ValueError(f'Native candidate for {target} must come from {expected_repo}.')
        if artifact != expected_artifact:
            raise ValueError(f'Native candidate artifact for {target} must be {expected_artifact}.')
        run_id = checks.positive_id(row.get('run_id'))
        attempt = checks.positive_id(row['attempt']) if row.get('attempt') is not None else None
        parsed[target] = {'repository': repo, 'workflow': expected_workflow,
                          'runId': run_id, 'attempt': attempt, 'artifactName': artifact}
    return parsed


def validate_native_candidate(candidate, target):
    if target not in NATIVE_PRODUCERS or not isinstance(candidate, dict):
        raise ValueError('Invalid native candidate binding.')
    expected_repo, expected_workflow, expected_artifact = NATIVE_PRODUCERS[target]
    if (set(candidate) != {'repository', 'workflow', 'runId', 'attempt', 'headSha', 'artifact'}
            or candidate['repository'] != expected_repo
            or candidate['workflow'] != expected_workflow
            or not re.fullmatch(r'[a-f0-9]{40}', str(candidate.get('headSha')))):
        raise ValueError('Native candidate producer identity is invalid for ' + target)
    checks.positive_id(candidate['runId'])
    checks.positive_id(candidate['attempt'])
    art = candidate['artifact']
    if (not isinstance(art, dict) or set(art) != {'id', 'name', 'size', 'sha256'}
            or art['name'] != expected_artifact
            or type(art.get('size')) is not int or art['size'] <= 0
            or not composition._sha(art.get('sha256'))):
        raise ValueError('Native candidate artifact binding is invalid for ' + target)
    checks.positive_id(art['id'])
    return candidate


def resolve_native_candidates(parsed, *, api=_artifacts_api):
    """Bind each requested native candidate to its exact completed run and artifact digest."""
    resolved = {}
    for target, spec in sorted(parsed.items()):
        repo, run_id, attempt = spec['repository'], spec['runId'], spec['attempt']
        endpoint = (f'repos/{repo}/actions/runs/{run_id}/attempts/{attempt}'
                    if attempt is not None else f'repos/{repo}/actions/runs/{run_id}')
        run = api('api', endpoint)
        if (run.get('id') != run_id or run.get('status') != 'completed'
                or run.get('conclusion') != 'success'
                or run.get('path') != spec['workflow']
                or (run.get('repository') or {}).get('full_name') != repo
                or not re.fullmatch(r'[a-f0-9]{40}', str(run.get('head_sha')))):
            raise ValueError(f'Native candidate run {repo}#{run_id} for {target} is not a successful {spec["workflow"]} run.')
        resolved_attempt = checks.positive_id(run.get('run_attempt'))
        if attempt is not None and resolved_attempt != attempt:
            raise ValueError(f'Native candidate attempt mismatch for {target}.')
        pages = api('api', '--paginate', '--slurp', f'repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100')
        matches = [row for page in pages for row in page.get('artifacts', [])
                   if row.get('name') == spec['artifactName'] and row.get('expired') is False]
        if len(matches) != 1:
            raise ValueError(f'Expected one non-expired {spec["artifactName"]} artifact on {repo}#{run_id}, found {len(matches)}.')
        row = matches[0]
        checksum = row.get('digest', '')
        if not isinstance(checksum, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', checksum):
            raise ValueError(f'Native candidate artifact {spec["artifactName"]} has no confirmed SHA256 digest.')
        resolved[target] = validate_native_candidate({
            'repository': repo,
            'workflow': spec['workflow'],
            'runId': run_id,
            'attempt': resolved_attempt,
            'headSha': run['head_sha'],
            'artifact': {
                'id': checks.positive_id(row['id']),
                'name': row['name'],
                'size': row['size_in_bytes'],
                'sha256': checksum[7:],
            },
        }, target)
    return resolved


def download_native_artifact(candidate, destination, *, token=None, retries=4):
    """Stream-download a verified GitHub Actions artifact ZIP and unpack it safely."""
    art = candidate['artifact']
    token = token or os.environ.get('ARTIFACTS_READ_TOKEN') or os.environ.get('GH_TOKEN')
    if not token:
        raise ValueError('Downloading a native candidate artifact requires a GitHub token.')

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    api_url = f'https://api.github.com/repos/{candidate["repository"]}/actions/artifacts/{art["id"]}/zip'
    req = urllib.request.Request(api_url, headers={
        'Authorization': f'Bearer {token}',
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'amplifier-release-delivery',
    })
    redirect_url = None
    try:
        with opener.open(req, timeout=60) as resp:
            redirect_url = resp.headers.get('Location')
    except urllib.error.HTTPError as err:
        if err.code in {301, 302, 303, 307, 308}:
            redirect_url = err.headers.get('Location')
        else:
            raise RuntimeError(f'Failed to resolve artifact download URL ({err.code}) for {art["name"]}.') from err
    if not redirect_url:
        raise RuntimeError(f'GitHub API did not return a download redirect for {art["name"]}.')

    archive_path = Path(destination).with_suffix('.zip')
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, retries + 1):
        downloaded = archive_path.stat().st_size if archive_path.exists() else 0
        if downloaded >= art['size']:
            break
        headers = {'User-Agent': 'amplifier-release-delivery'}
        if downloaded:
            headers['Range'] = f'bytes={downloaded}-'
        dl_req = urllib.request.Request(redirect_url, headers=headers)
        try:
            with urllib.request.urlopen(dl_req, timeout=120) as resp:
                mode = 'ab' if (downloaded and resp.status == 206) else 'wb'
                with archive_path.open(mode) as stream:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        stream.write(chunk)
        except OSError:
            if attempt == retries:
                raise
            time.sleep(min(5, attempt * 2))
            continue
        break

    if archive_path.stat().st_size != art['size'] or bundles._digest(archive_path) != art['sha256']:
        raise ValueError(f'Downloaded native artifact {art["name"]} differs from its frozen SHA256/size.')

    dest = Path(destination).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member = bundles._path(info.filename)
            target_path = (dest / member).resolve()
            if not target_path.is_relative_to(dest):
                raise ValueError('Native artifact member escapes destination.')
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as incoming, target_path.open('wb') as outgoing:
                shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
    archive_path.unlink(missing_ok=True)
    return dest


def application_contract_from_asset(item, *, read=None, cache=None):
    """Read and validate the canonical application.json['contract'] from a SHA-bound application ZIP."""
    read = channels.read_public if read is None else read
    key = (item['url'], item['sha256'], item['size'])
    if cache is not None and key in cache:
        return cache[key]
    raw = read_asset(item, limit=composition.MAX_BYTES, read=read)
    package, descriptor = composition._application_archive(io.BytesIO(raw))
    try:
        contract = descriptor['contract']
    finally:
        package.close()
    if cache is not None:
        cache[key] = contract
    return contract


def make_plan(selected, snapshot, targets, assets, *, sequences=None, read=None,
              recipes=None, native_candidates=None, verify_application_contract=False):
    """Freeze public selections once. A native installer is never silently dropped."""
    read = channels.read_public if read is None else read
    selected = check_identity(selected)
    targets = set(targets)
    if not targets or targets - smoke_owner.RUNNERS.keys():
        raise ValueError('Every declared target needs a native runner.')
    native_candidates = dict(native_candidates or {})
    if set(native_candidates) - targets:
        raise ValueError('Native candidates include an undeclared target.')
    for target, cand in native_candidates.items():
        validate_native_candidate(cand, target)
    listing = channels.catalog(snapshot['catalog'])
    basis_channel, basis_entries = retention_basis(listing)
    if set(basis_entries) != targets:
        raise ValueError(f'{basis_channel.capitalize()} must supply a qualified runtime for every declared target.')
    if (not isinstance(sequences, dict) or type(sequences.get('maximum')) is not int
            or sequences['maximum'] < 0 or not composition._sha(sequences.get('inventorySha256'))):
        raise ValueError('Freeze the published recipe inventory before allocating a sequence.')
    cache, maximum = {} if recipes is None else recipes, sequences['maximum']
    for entries in listing['channels'].values():
        for target, chosen in entries.items():
            key = _recipe_key(chosen, target)
            if cache.get(key) is None:
                cache[key] = composition.validate_recipe(channels.decode(read_asset(chosen, read=read)), target=target)
            previous = cache[key]
            if tuple(map(int, previous['version'].split('.'))) >= tuple(map(int, selected['version'].split('.'))):
                raise ValueError('A channel already selects this or a newer version; inspect its existing delivery plan.')
            maximum = max(maximum, previous['sequence'])
    inputs = {}
    for target in sorted(targets):
        if target in native_candidates:
            inputs[target] = {'nativeCandidate': native_candidates[target]}
            continue
        chosen = basis_entries[target]
        recipe = cache[_recipe_key(chosen, target)]
        if recipe.get('native') is not None:
            raise ValueError('This selection includes a native installer. Supply a newly bound native candidate before delivery.')
        manifest = channels.decode(read_asset(recipe['manifest'], limit=bundles.MAX_MANIFEST_BYTES, read=read),
                                   limit=bundles.MAX_MANIFEST_BYTES)
        descriptor = manifest.get('composition', {})
        if (manifest.get('version') != recipe['version'] or manifest.get('source') != recipe['revision']
                or manifest.get('target') != target or descriptor.get('kind') != 'amplifier-composed-payload'
                or not composition._sha(descriptor.get('runtimeInputSha256'))):
            raise ValueError('The public runtime has no exact composed input closure.')
        inputs[target] = {'origin': {'artifact': chosen, 'recipe': recipe},
                          'runtimeInputSha256': descriptor['runtimeInputSha256']}
    version = selected['version']
    names = {'application': f'amplifier-application-{version}.zip',
             'wheel': f'amplifier_unified-{version}-py3-none-any.whl',
             'sdist': f'amplifier_unified-{version}.tar.gz'}
    if any(re.fullmatch(r'amplifier-release-.*\.json', name) for name in assets):
        raise ValueError('Recipes already exist without this delivery plan; inspect the original publisher before resuming.')
    application = {key: asset(assets[name]) for key, name in names.items()}
    if any(item['url'] != composition.RELEASE_URL + selected['tag'] + '/' + names[key]
           for key, item in application.items()):
        raise ValueError('Application assets belong to another release.')
    if verify_application_contract and any('origin' in row for row in inputs.values()):
        contract_cache = {}
        new_contract = application_contract_from_asset(application['application'], read=read, cache=contract_cache)
        for target, row in sorted(inputs.items()):
            if 'origin' not in row:
                continue
            promoted_app = row['origin']['recipe']['application']
            promoted_contract = application_contract_from_asset(promoted_app, read=read, cache=contract_cache)
            if new_contract != promoted_contract:
                diff_keys = sorted(
                    key for key in (set(new_contract) | set(promoted_contract))
                    if new_contract.get(key) != promoted_contract.get(key)
                )
                raise ValueError(
                    f'Refusing to freeze a retain-compatible-recommended plan for {target}: '
                    f'canonical applicationContract differs ({", ".join(diff_keys)}). '
                    f'Run scripts/refresh_runtimes.py --publication-run {selected["publisher"]["id"]} --deliver '
                    'to build and deliver fresh native runtimes.'
                )
    policy = 'selected-native-candidates' if native_candidates else 'retain-compatible-recommended'
    return {'schemaVersion': 1, 'kind': 'hosted-application-delivery', **selected,
            'runtimePolicy': policy, 'sequence': maximum + 1,
            'publishedSequences': sequences, 'catalogBefore': snapshot, 'application': application, 'targets': inputs}


def validate_plan(plan, *, selected=None, targets=None):
    check_identity(plan)
    policy = plan.get('runtimePolicy')
    if (plan.get('schemaVersion') != 1 or plan.get('kind') != 'hosted-application-delivery'
            or policy not in RUNTIME_POLICIES
            or type(plan.get('sequence')) is not int or plan['sequence'] < 1
            or not isinstance(plan.get('targets'), dict) or not plan['targets']
            or set(plan['targets']) - smoke_owner.RUNNERS.keys()):
        raise ValueError('Invalid frozen application delivery plan.')
    if selected is not None and any(plan.get(key) != selected.get(key) for key in
                                  ('version', 'revision', 'tag', 'publisher', 'publicationStatus')):
        raise ValueError('The retained delivery plan belongs to a different publisher or source.')
    if targets is not None and set(plan['targets']) != set(targets):
        raise ValueError('The delivery plan differs from the source-declared platform set.')
    before = plan['catalogBefore']
    channels.catalog(before['catalog'])
    if not re.fullmatch(r'[a-f0-9]{40}', str(before.get('commit'))) or not composition._sha(before.get('sha256')):
        raise ValueError('The delivery plan has no exact channel parent.')
    for item in plan['application'].values():
        composition.validate_artifact(item)
    native_count = 0
    for target, row in plan['targets'].items():
        if not isinstance(row, dict):
            raise ValueError('Invalid target plan entry.')
        if 'nativeCandidate' in row:
            if policy != 'selected-native-candidates' or set(row) != {'nativeCandidate'}:
                raise ValueError('Native candidate entry is only allowed under selected-native-candidates policy.')
            validate_native_candidate(row['nativeCandidate'], target)
            native_count += 1
        else:
            recipe = composition.validate_recipe(row['origin']['recipe'], target=target)
            composition.validate_artifact(row['origin']['artifact'])
            if (recipe.get('native') is not None or recipe['sequence'] >= plan['sequence']
                    or not composition._sha(row.get('runtimeInputSha256'))):
                raise ValueError('The retained runtime selection is invalid.')
    if policy == 'selected-native-candidates' and native_count == 0:
        raise ValueError('selected-native-candidates policy requires at least one bound native candidate.')
    return plan


def read_plan(item, *, selected=None, targets=None):
    """Read the exact composite plan with its shared size and identity checks."""
    raw = read_asset(item, limit=MAX_PLAN_BYTES)
    return raw, validate_plan(channels.decode(raw, limit=MAX_PLAN_BYTES), selected=selected, targets=targets)


def runtime_refresh_required(pyproject_text, version):
    """Return True when the published source declares runtime refresh required for exact version."""
    from scripts.release import runtime_refresh_required as _check
    return _check(pyproject_text, version)


def fetch_source_pyproject(repository, revision):
    """Read pyproject.toml at an exact committed SHA through GitHub's read-only contents API."""
    import base64
    if not re.fullmatch(r'[a-f0-9]{40}', str(revision)):
        raise ValueError('Published source revision must be a 40-char commit SHA.')
    payload = checks.gh('api', f'repos/{repository}/contents/pyproject.toml?ref={revision}')
    if not isinstance(payload, dict) or payload.get('encoding') != 'base64' or not isinstance(payload.get('content'), str):
        raise ValueError('Could not read pyproject.toml from the exact published revision.')
    return base64.b64decode(payload['content']).decode('utf-8')


def resolve_workflow_status(result, event_name, *, read_pyproject=fetch_source_pyproject):
    """Compute the workflow control status without altering the verified publication identity."""
    status = result['publicationStatus']
    if status != 'published' or event_name != 'workflow_run':
        return status
    text = read_pyproject(REPOSITORY, result['revision'])
    if runtime_refresh_required(text, result['version']):
        return 'deferred-for-runtime-refresh'
    return status


def freeze_plan(selected, root, output, *, native_candidates_text=''):
    from scripts.consumer_release_handoff import delivery_policy
    selected = check_identity(selected)
    if git_head(root) != selected['revision']:
        raise ValueError('Plan must use the exact published source.')
    targets, independent = delivery_policy(root)
    if not independent:
        raise ValueError('This source has not selected independent application delivery.')
    pyproject_path = Path(root) / 'pyproject.toml'
    refresh_required = (
        runtime_refresh_required(pyproject_path.read_text(encoding='utf-8'), selected['version'])
        if pyproject_path.is_file() else False
    )
    parsed_candidates = parse_native_candidates(native_candidates_text, targets=targets)
    assets = inventory(selected['tag'])
    if PLAN in assets:
        raw, value = read_plan(asset(assets[PLAN]), selected=selected, targets=targets)
        if parsed_candidates:
            existing_runs = {
                t: (row['nativeCandidate']['repository'], row['nativeCandidate']['runId'])
                for t, row in value['targets'].items() if 'nativeCandidate' in row
            }
            requested_runs = {t: (spec['repository'], spec['runId']) for t, spec in parsed_candidates.items()}
            if existing_runs != requested_runs:
                raise ValueError('An existing frozen plan has different native candidates; inspect it before resuming.')
            for t, spec in parsed_candidates.items():
                if spec['attempt'] is not None and value['targets'][t]['nativeCandidate']['attempt'] != spec['attempt']:
                    raise ValueError('An existing frozen plan has a different native candidate attempt; inspect it before resuming.')
    else:
        if refresh_required and set(parsed_candidates) != set(targets):
            missing = ', '.join(sorted(set(targets) - set(parsed_candidates)))
            raise ValueError(
                'This release requires freshly rebuilt native candidates for every declared target before channel delivery '
                f'(missing: {missing}). Run scripts/refresh_runtimes.py --publication-run '
                f"{selected['publisher']['id']} --deliver."
            )
        snapshot = catalog_snapshot()
        # Share exact immutable metadata only until this fresh plan is complete.
        # At most one entry per channel/target; no retained or cross-run cache.
        recipes = {_recipe_key(chosen, target): None
                   for entries in channels.catalog(snapshot['catalog'])['channels'].values()
                   for target, chosen in entries.items()}
        sequences = published_sequences(recipes=recipes)
        resolved_candidates = resolve_native_candidates(parsed_candidates) if parsed_candidates else None
        value = make_plan(selected, snapshot, targets, assets, sequences=sequences, recipes=recipes,
                          native_candidates=resolved_candidates,
                          verify_application_contract=(set(parsed_candidates) != set(targets)))
        value['preparedToolRevision'] = trusted_tools()
        raw = encoded(value)
        if len(raw) > MAX_PLAN_BYTES:
            raise ValueError('The delivery plan exceeds its composite metadata bound; nothing was uploaded.')
        with tempfile.TemporaryDirectory(prefix='release-plan-') as temporary:
            path = Path(temporary) / PLAN
            path.write_bytes(raw)
            # An uncertain upload is inspected once; no overwrite or second plan.
            completed = subprocess.run(['gh', 'release', 'upload', selected['tag'], str(path), '--repo', REPOSITORY],
                                       capture_output=True, text=True)
            observed = inventory(selected['tag'])
            if (PLAN not in observed
                    or read_plan(asset(observed[PLAN]), selected=selected, targets=targets)[0] != raw):
                raise RuntimeError('Frozen plan upload was not confirmed; inspect this delivery before retrying.')
            if completed.returncode:
                print('The original plan upload was confirmed after an uncertain response.')
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    with Path(output).open('xb') as stream:
        stream.write(raw)
    return value


def bound_recipe(plan, target, recipe):
    recipe = composition.validate_recipe(recipe, target=target)
    target_plan = plan['targets'][target]
    if (any(recipe[key] != plan[key] for key in ('version', 'revision', 'sequence'))
            or recipe['application'] != plan['application']['application']
            or recipe.get('native') is not None):
        raise ValueError('Target recipe differs from the frozen application/runtime selection.')
    if 'nativeCandidate' in target_plan:
        url = recipe['runtime']['url']
        prefix = composition.RELEASE_URL + plan['tag'] + '/amplifier-runtime-'
        if not url.startswith(prefix) or not url.endswith(f'-{target}.zip'):
            raise ValueError('Native candidate recipe must bind its published runtime asset on this release tag.')
    elif recipe['runtime'] != target_plan['origin']['recipe']['runtime']:
        raise ValueError('Target recipe differs from the frozen application/runtime selection.')
    return recipe


def deliver_target(plan, target, output, *, root=ROOT, download_native=download_native_artifact):
    """Compose and publish without executing any downloaded application code."""
    from scripts import package_consumer_composition as producer
    from scripts.package_consumer_archive import seal_composed
    from scripts.platform_release import publish_composition
    from scripts import release
    validate_plan(plan)
    if target not in plan['targets'] or channels.target() != target or git_head(root) != plan['revision']:
        raise ValueError('Delivery needs the selected source on its exact native runner.')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    target_plan = plan['targets'][target]
    native_candidate = target_plan.get('nativeCandidate')
    result = {'schemaVersion': 1, 'kind': 'hosted-application-target', 'status': 'failed',
        'publisher': plan['publisher'], 'planSha256': digest(encoded(plan)),
        **{key: plan[key] for key in ('version', 'revision', 'sequence')}, 'target': target,
        'workflowRun': checks.positive_id(os.environ['GITHUB_RUN_ID']),
        'workflowAttempt': checks.positive_id(os.environ['GITHUB_RUN_ATTEMPT']),
        'toolRevision': os.environ['GITHUB_SHA'],
        'phase': 'download', 'runtimeRebuilt': native_candidate is not None}
    if native_candidate is not None:
        result['nativeCandidate'] = native_candidate
    began = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix='delivery-') as temporary:
            temporary = Path(temporary).resolve()
            dist = temporary / 'dist'
            dist.mkdir()
            paths = {}
            native_dir = None
            if native_candidate is not None:
                for key, item in plan['application'].items():
                    paths[key] = dist / Path(urlsplit(item['url']).path).name
                    channels.fetch(item, paths[key])
                native_dir = download_native(native_candidate, temporary / 'native')
                comp_inputs = read_json(native_dir / 'composition/inputs.json')
                runtime_meta = comp_inputs.get('runtime', {})
                runtime_name = runtime_meta.get('name', '')
                if not isinstance(runtime_name, str) or not re.fullmatch(
                        rf'amplifier-runtime-[0-9]+\.[0-9]+\.[0-9]+-{re.escape(target)}\.zip', runtime_name):
                    raise ValueError('Native candidate composition inputs do not name a valid runtime archive.')
                source_runtime = native_dir / 'composition' / runtime_name
                paths['runtime'] = dist / runtime_name
                shutil.copyfile(source_runtime, paths['runtime'])
                original_app_meta = comp_inputs.get('application', {})
                original_app_name = original_app_meta.get('name', '') if isinstance(original_app_meta, dict) else ''
                original_app_match = (
                    re.fullmatch(r'amplifier-application-([0-9]+\.[0-9]+\.[0-9]+)\.zip', original_app_name)
                    if isinstance(original_app_name, str) else None
                )
                if original_app_match and original_app_name != paths['application'].name:
                    original_app_path = native_dir / 'composition' / original_app_name
                    if not original_app_path.exists():
                        original_tag = 'v' + original_app_match.group(1)
                        channels.fetch(
                            {'url': composition.RELEASE_URL + original_tag + '/' + original_app_name,
                             'sha256': original_app_meta.get('sha256'),
                             'size': original_app_meta.get('size')},
                            original_app_path,
                        )
                runtime_url = composition.RELEASE_URL + plan['tag'] + '/' + runtime_name
                runtime_input_sha256 = runtime_meta.get('inputSha256')
            else:
                inputs = {**plan['application'], 'runtime': target_plan['origin']['recipe']['runtime']}
                for key, item in inputs.items():
                    paths[key] = dist / Path(urlsplit(item['url']).path).name
                    channels.fetch(item, paths[key])
                runtime_url = inputs['runtime']['url']
                runtime_input_sha256 = target_plan['runtimeInputSha256']
            result['phase'] = 'compose'
            name = f'amplifier-unified-{plan["version"]}-{target}.manifest.json'
            try:
                composed = producer.release(paths['application'], paths['runtime'], dist,
                    application_url=plan['application']['application']['url'], runtime_url=runtime_url,
                    manifest_url=composition.RELEASE_URL + plan['tag'] + '/' + name,
                    runtime_input_sha256=runtime_input_sha256, sequence=plan['sequence'])
            except ValueError as error:
                raise ValueError('The selected runtime cannot be reused. Qualify and publish a compatible runtime '
                                 'through the existing native producer before a new delivery plan.') from error
            recipe_path, manifest_path = (Path(composed[key]['path']) for key in ('recipe', 'manifest'))
            recipe = bound_recipe(plan, target, read_json(recipe_path))
            result['phase'] = 'seal'
            archive = seal_composed(paths['application'], paths['runtime'], manifest_path,
                                    temporary / 'sealed', recipe=recipe)
            sealed_path = Path(archive['archive'])
            shutil.move(sealed_path, dist / sealed_path.name)
            # Portable finite receipts still identify the same bytes. The
            # canonical publisher resolves only basenames inside its dist.
            for key in ('recipe', 'manifest'):
                composed[key]['path'] = Path(composed[key]['path']).name
            archive.update(archive=Path(archive['archive']).name, manifest=Path(archive['manifest']).name)
            write(output / 'composition.json', composed)
            write(output / 'archive.json', archive)
            shutil.copyfile(recipe_path, output / 'recipe.json')
            shutil.copyfile(manifest_path, output / 'manifest.json')
            result['phase'] = 'publish'
            published = publish_composition(root, REPOSITORY, plan['tag'], plan['revision'], dist,
                owner=release, recipe_receipt=output / 'composition.json',
                native_original=native_dir,
                host_archive_receipt=output / 'archive.json', sealed_archive=archive)
            write(output / 'publication.json', published)
            result['recipe'] = {'url': composition.RELEASE_URL + plan['tag'] + '/' + recipe_path.name,
                                **{key: composed['recipe'][key] for key in ('sha256', 'size')}}
            result['archive'] = {'url': composition.RELEASE_URL + plan['tag'] + '/' + archive['archive'],
                                'sha256': archive['sha256'], 'size': (dist / archive['archive']).stat().st_size}
            result.update(status='published', phase='awaiting-public-native-smoke')
    except Exception as error:
        result['errorType'] = type(error).__name__
        raise
    finally:
        result['seconds'] = round(time.monotonic() - began, 3)
        write(output / 'target.json', result)
    return result


def qualify_target(plan, target, output):
    """A separate token-free step executes the existing isolated native probe."""
    if os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'):
        raise ValueError('Run native package smoke in its separate step without a publication token.')
    result_path = Path(output) / 'target.json'
    result = read_json(result_path)
    if (result.get('status') != 'published' or result.get('target') != target
            or result.get('planSha256') != digest(encoded(validate_plan(plan)))
            or result.get('workflowRun') != checks.positive_id(os.environ['GITHUB_RUN_ID'])
            or result.get('workflowAttempt') != checks.positive_id(os.environ['GITHUB_RUN_ATTEMPT'])
            or result.get('toolRevision') != os.environ['GITHUB_SHA']):
        raise ValueError('Native smoke requires this attempt\'s exact published composition.')
    result.update(status='failed', phase='public-native-smoke')
    try:
        smoke = smoke_owner.smoke(result['recipe'])
        write(Path(output) / 'smoke.json', smoke)
        result.update(status='passed', phase='complete', smoke=smoke)
    except Exception as error:
        result['errorType'] = type(error).__name__
        raise
    finally:
        temporary = result_path.with_suffix('.next.json')
        write(temporary, result)
        temporary.replace(result_path)
    return result


def target_results(plan, folder):
    """A failed newer attempt cannot be hidden by an earlier passing artifact."""
    validate_plan(plan)
    grouped = {target: [] for target in plan['targets']}
    run_id = checks.positive_id(os.environ['GITHUB_RUN_ID'])
    for path in Path(folder).rglob('target.json'):
        row = read_json(path)
        if (row.get('target') not in grouped or row.get('kind') != 'hosted-application-target'
                or row.get('publisher') != plan['publisher'] or row.get('workflowRun') != run_id
                or row.get('toolRevision') != os.environ['GITHUB_SHA']
                or row.get('planSha256') != digest(encoded(plan))):
            raise ValueError('Target evidence belongs to another delivery.')
        checks.positive_id(row.get('workflowAttempt'))
        grouped[row['target']].append((row, path.parent))
    selected = {}
    for target, candidates in grouped.items():
        if not candidates:
            raise ValueError('A declared target has no original result: ' + target)
        latest = max(row['workflowAttempt'] for row, _ in candidates)
        matches = [(row, path) for row, path in candidates if row['workflowAttempt'] == latest]
        if len(matches) != 1 or matches[0][0].get('status') != 'passed':
            raise ValueError('The latest target result is not one complete success: ' + target)
        row, path = matches[0]
        if row.get('nativeCandidate') != plan['targets'][target].get('nativeCandidate'):
            raise ValueError('Target native candidate evidence differs from the frozen plan: ' + target)
        recipe = bound_recipe(plan, target, read_json(path / 'recipe.json'))
        if digest((path / 'recipe.json').read_bytes()) != row['recipe']['sha256']:
            raise ValueError('Target recipe evidence changed.')
        # Existing promotion owner checks exact native smoke binding below.
        if read_json(path / 'smoke.json') != row['smoke']:
            raise ValueError('Target smoke evidence changed.')
        selected[target] = {'artifact': row['recipe'], 'recipe': recipe, 'smoke': row['smoke'],
                            'archive': row['archive'], 'workflowAttempt': row['workflowAttempt'],
                            'toolRevision': row['toolRevision']}
    return selected


def promoted_catalog(plan, selections, *, target_channels=DEFAULT_PROMOTION_CHANNELS, base_catalog=None):
    if set(selections) != set(plan['targets']):
        raise ValueError('Promotion requires every declared target together.')
    selected_channels = parse_channels(target_channels)
    result = channels.catalog(base_catalog) if base_catalog is not None else plan['catalogBefore']['catalog']
    for target in sorted(selections):
        row = selections[target]
        recipe = bound_recipe(plan, target, row['recipe'])
        promotion.check_public_smoke(row.get('smoke'), row.get('artifact'), recipe)
        for chosen in selected_channels:
            result = promotion.promote(
                result,
                row,
                chosen,
                smoke=row['smoke'],
                recommend=(chosen == 'recommended'),
            )
    return result


def publish_catalog(plan, desired, *, api=checks.gh, target_channels=None, expected_sha256=None):
    """One fast-forward Git update; uncertain writes are read, never replayed.

    Uses per-file CAS on `channels.json` so concurrent commits to disjoint files
    on `release-channels` (such as `shells.json` or Mac Sparkle feeds) never
    abort a host delivery, while a competing `channels.json` write still fails closed.
    """
    import release_channels_branch as branch_writer
    expected = expected_sha256 if expected_sha256 is not None else plan['catalogBefore']['sha256']
    selected_channels = parse_channels(target_channels) if target_channels is not None else None
    channel_suffix = f' to {", ".join(selected_channels)}' if selected_channels is not None else ''
    return branch_writer.commit_files(
        REPOSITORY,
        BRANCH,
        {'channels.json': encoded(desired)},
        expected_sha256={'channels.json': expected},
        message=f'Deliver Amplifier {plan["version"]}{channel_suffix} on all declared platforms',
        api=api,
        use_blobs=False,
    )


def public_readback(desired, *, channel=None, read=channels.read_public, sleep=time.sleep, clock=time.monotonic,
                    timeout=360):
    """Wait for the public catalog to serve `desired`: the whole catalog, or one channel's selections."""
    deadline = clock() + timeout
    while True:
        raw = read(channels.CATALOG_URL)
        observed = channels.catalog(channels.decode(raw))
        if (observed if channel is None else observed['channels'][channel]) == desired:
            return {'url': channels.CATALOG_URL, 'sha256': digest(raw), 'catalog': observed}
        if clock() >= deadline:
            raise RuntimeError('Channel commit succeeded but ordinary public propagation is pending. Resume this delivery; do not republish.')
        # Ordinary URL and cache semantics only; no cache-busting alternate URL.
        sleep(min(3, max(0, deadline - clock())))


def installed_smoke_record(plan, run, jobs, artifact, raw):
    """Bind the existing smoke owner's actual install step and original artifact."""
    if (run.get('event') != 'workflow_run' or run.get('path') != '.github/workflows/post-release.yml'
            or run.get('head_branch') != 'main' or run.get('status') != 'completed'
            or run.get('conclusion') != 'success'
            or (run.get('repository') or {}).get('full_name') != REPOSITORY
            or (run.get('head_repository') or {}).get('full_name') != REPOSITORY):
        raise ValueError('Installed-package proof requires its successful original automatic owner.')
    resolve = [job for job in jobs if job.get('name') == 'resolve']
    if (len(resolve) != 1 or resolve[0].get('conclusion') != 'success'
            or resolve[0].get('run_id') != run['id']
            or resolve[0].get('run_attempt') != run['run_attempt']
            or resolve[0].get('head_sha') != run['head_sha']):
        raise ValueError('Installed-package owner job identity is unconfirmed.')
    installed = [step for step in resolve[0].get('steps', [])
                 if step.get('name') == 'Verify and install the published assets outside the checkout']
    if len(installed) != 1 or installed[0].get('conclusion') != 'success':
        raise ValueError('The original installed-package check has not passed.')
    if (artifact.get('name') != 'published-asset-verification' or artifact.get('expired') is not False
            or (artifact.get('workflow_run') or {}).get('id') != run['id']
            or (artifact.get('workflow_run') or {}).get('head_sha') != run['head_sha']
            or artifact.get('digest') != 'sha256:' + digest(raw)):
        raise ValueError('Installed-package original artifact is not bound to its owner.')
    from datetime import datetime
    created = datetime.fromisoformat(artifact['created_at'])
    if not datetime.fromisoformat(resolve[0]['started_at']) <= created <= datetime.fromisoformat(resolve[0]['completed_at']):
        raise ValueError('Installed-package artifact belongs to a different attempt.')
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        if package.namelist() != ['verification.json'] or package.getinfo('verification.json').file_size > 64 * 1024:
            raise ValueError('Installed-package artifact has unexpected members.')
        result = channels.decode(package.read('verification.json'))
    expected = {Path(urlsplit(item['url']).path).name: item['sha256'] for item in plan['application'].values()}
    if (result.get('version') != plan['version'] or result.get('revision') != plan['revision']
            or result.get('verified') is not True or result.get('commonApplicationVerified') is not True
            or result.get('assets') != expected):
        raise ValueError('Installed-package proof refers to different application bytes.')
    return {'status': 'passed', 'runId': run['id'], 'attempt': run['run_attempt'],
            'jobId': resolve[0]['id'], 'artifactId': artifact['id'], 'transportSha256': digest(raw),
            'version': plan['version'], 'revision': plan['revision'], 'assets': expected}


def await_installed_smoke(plan, *, timeout=900):
    """Observe the already automatic smoke; never dispatch another verification."""
    deadline, seen = time.monotonic() + timeout, set()
    publisher = checks.gh('api', f'repos/{REPOSITORY}/actions/runs/{plan["publisher"]["id"]}'
                         f'/attempts/{plan["publisher"]["attempt"]}')
    while True:
        runs = checks.gh('api', f'repos/{REPOSITORY}/actions/workflows/post-release.yml/runs'
                         '?event=workflow_run&per_page=100')['workflow_runs']
        for run in sorted(runs, key=lambda row: row['created_at']):
            key = (run['id'], run['run_attempt'])
            if run['created_at'] < publisher['created_at'] or run['status'] != 'completed' or key in seen:
                continue
            pages = checks.gh('api', '--paginate', '--slurp',
                f'repos/{REPOSITORY}/actions/runs/{run["id"]}/artifacts?per_page=100')
            candidates = [row for page in pages for row in page['artifacts']
                          if row['name'] == 'published-asset-verification' and row.get('expired') is False]
            for artifact in candidates:
                if artifact.get('size_in_bytes', 0) > 128 * 1024:
                    raise ValueError('Installed verification artifact exceeds its bound.')
                raw = subprocess.check_output(['gh', 'api',
                    f'repos/{REPOSITORY}/actions/artifacts/{checks.positive_id(artifact["id"])}/zip'])
                if artifact.get('digest') != 'sha256:' + digest(raw):
                    raise ValueError('Installed verification transport changed.')
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    if archive.namelist() != ['verification.json'] or archive.getinfo('verification.json').file_size > 64 * 1024:
                        raise ValueError('Invalid original installed verification artifact.')
                    value = channels.decode(archive.read('verification.json'))
                if (value.get('version'), value.get('revision')) != (plan['version'], plan['revision']):
                    continue
                jobs = checks.gh('api', '--paginate', '--slurp',
                    f'repos/{REPOSITORY}/actions/runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs?per_page=100')
                return installed_smoke_record(plan, run, [job for page in jobs for job in page['jobs']], artifact, raw)
            seen.add(key)
        if time.monotonic() >= deadline:
            raise RuntimeError('The original automatic installed-package smoke is not confirmed. '
                               'Inspect that owner before resuming delivery; no channels changed.')
        time.sleep(15)


def promote(plan, folder, output, *, target_channels=DEFAULT_PROMOTION_CHANNELS):
    selected_channels = parse_channels(target_channels)
    selections = target_results(plan, folder)
    for target, selected in selections.items():
        if smoke_owner.public_recipe(selected['artifact'], target, channels.read_public) != selected['recipe']:
            raise ValueError('Public recipe changed since its native smoke.')
    desired = promoted_catalog(plan, selections, target_channels=selected_channels)
    installed = await_installed_smoke(plan)
    write(Path(output).with_name('installed-package-smoke.json'), installed)
    commit = publish_catalog(plan, desired, target_channels=selected_channels)
    # This finite write survives a propagation timeout; it never says delivered.
    write(Path(output).with_name('channel-write.json'), {'status': 'committed', 'commit': commit,
        'publisher': plan['publisher'], 'version': plan['version'], 'revision': plan['revision'],
        'promotedChannels': list(selected_channels)})
    observed = public_readback(desired)
    includes_recommended = 'recommended' in selected_channels
    result = {'schemaVersion': 1, 'kind': 'hosted-application-delivery-result',
        'status': 'channels-promoted', 'publisher': plan['publisher'],
        'version': plan['version'], 'revision': plan['revision'], 'tag': plan['tag'],
        'sequence': plan['sequence'], 'planSha256': digest(encoded(plan)),
        'promotedChannels': list(selected_channels),
        'delivery': {'id': checks.positive_id(os.environ['GITHUB_RUN_ID']),
                     'attempt': checks.positive_id(os.environ['GITHUB_RUN_ATTEMPT']),
                     'revision': os.environ['GITHUB_SHA']},
        'catalogCommit': commit, 'publicReadback': observed, 'targets': selections,
        'legacyAdvertisement': 'pending' if includes_recommended else 'deferred-until-recommended',
        'installedPackageSmoke': installed}
    write(output, result)
    return result


def _download_artifact_zip(artifact_id):
    return subprocess.check_output([
        'gh', 'api', f'repos/{REPOSITORY}/actions/artifacts/{checks.positive_id(artifact_id)}/zip',
    ])


def _extract_delivery_json(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        names = archive.namelist()
        if 'delivery.json' not in names:
            raise ValueError('Delivery result artifact is missing delivery.json.')
        info = archive.getinfo('delivery.json')
        if info.is_dir() or info.file_size > MAX_PLAN_BYTES:
            raise ValueError('Delivery result artifact entry exceeds its bound.')
        return channels.decode(archive.read('delivery.json'), limit=MAX_PLAN_BYTES)


def _validate_delivery_run(run):
    return (
        isinstance(run, dict)
        and run.get('path') == '.github/workflows/release-delivery.yml'
        and run.get('head_branch') == 'main'
        and run.get('event') in {'workflow_run', 'workflow_dispatch'}
        and run.get('status') == 'completed'
        and run.get('conclusion') == 'success'
        and (run.get('repository') or {}).get('full_name') == REPOSITORY
        and (run.get('head_repository') or {}).get('full_name') == REPOSITORY
        and bool(re.fullmatch(r'[a-f0-9]{40}', str(run.get('head_sha', ''))))
    )


def _load_delivery_result_artifact(run, plan, plan_sha, *, api=checks.gh, download=_download_artifact_zip, strict=False):
    if not _validate_delivery_run(run):
        if strict:
            raise ValueError('Selected delivery run is not a completed successful release-delivery.yml run on main.')
        return None
    run_id = checks.positive_id(run.get('id'))
    attempt = checks.positive_id(run.get('run_attempt'))
    expected_name = f'delivery-result-{run_id}-{attempt}'
    pages = api('api', '--paginate', '--slurp', f'repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100')
    matches = [
        row for page in pages for row in page.get('artifacts', [])
        if row.get('name') == expected_name and row.get('expired') is False
    ]
    if len(matches) != 1:
        if strict:
            raise ValueError(f'Expected one non-expired {expected_name} artifact on run {run_id}, found {len(matches)}.')
        return None
    art = matches[0]
    if (art.get('size_in_bytes', 0) > MAX_PLAN_BYTES
            or (art.get('workflow_run') or {}).get('id') != run_id
            or (art.get('workflow_run') or {}).get('head_sha') != run['head_sha']):
        raise ValueError('Delivery result artifact provenance does not match its workflow run.')
    raw = download(art['id'])
    if art.get('digest') != 'sha256:' + digest(raw):
        raise ValueError('Delivery result artifact transport digest mismatch.')
    record = _extract_delivery_json(raw)
    if record.get('planSha256') != plan_sha or record.get('version') != plan['version']:
        if strict:
            raise ValueError('Delivery result artifact belongs to a different release or frozen plan.')
        return None
    expected_delivery = {'id': run_id, 'attempt': attempt, 'revision': run['head_sha']}
    if (record.get('schemaVersion') != 1 or record.get('kind') != 'hosted-application-delivery-result'
            or record.get('status') != 'channels-promoted'
            or any(record.get(k) != plan.get(k) for k in ('version', 'revision', 'tag', 'sequence', 'publisher'))
            or record.get('delivery') != expected_delivery
            or record.get('installedPackageSmoke', {}).get('status') != 'passed'
            or not isinstance(record.get('targets'), dict)
            or set(record['targets']) != set(plan['targets'])):
        raise ValueError('Delivery result artifact failed provenance verification.')
    return record


def find_delivery_evidence(plan, plan_sha, *, delivery_run_id=None, api=checks.gh, download=_download_artifact_zip):
    """Recover verified delivery evidence for an already-delivered release."""
    if delivery_run_id is not None:
        run_id = checks.positive_id(delivery_run_id)
        run = api('api', f'repos/{REPOSITORY}/actions/runs/{run_id}')
        return _load_delivery_result_artifact(run, plan, plan_sha, api=api, download=download, strict=True)
    publisher = api(
        'api',
        f'repos/{REPOSITORY}/actions/runs/{plan["publisher"]["id"]}/attempts/{plan["publisher"]["attempt"]}',
    )
    created_floor = publisher.get('created_at', '')
    for page in range(1, 6):
        data = api('api', f'repos/{REPOSITORY}/actions/workflows/release-delivery.yml/runs'
                          f'?status=success&branch=main&per_page=100&page={page}')
        runs = data.get('workflow_runs', []) if isinstance(data, dict) else []
        for run in runs:
            if created_floor and run.get('created_at', '') < created_floor:
                continue
            found = _load_delivery_result_artifact(run, plan, plan_sha, api=api, download=download, strict=False)
            if found is not None:
                return found
        if len(runs) < 100:
            break
    raise ValueError(f'No verified completed release-delivery.yml run found for {plan["tag"]}.')


def _check_staged_monotonicity(plan, selections, current_catalog, selected_channels, *, read=channels.read_public):
    target_ver = tuple(map(int, plan['version'].split('.')))
    target_seq = plan['sequence']
    recipe_cache = {}
    for chosen in selected_channels:
        entries = current_catalog['channels'].get(chosen, {})
        for target, row in sorted(selections.items()):
            existing = entries.get(target)
            if existing is None or existing == row['artifact']:
                continue
            key = _recipe_key(existing, target)
            if key not in recipe_cache:
                recipe_cache[key] = composition.validate_recipe(
                    channels.decode(read_asset(existing, read=read)), target=target,
                )
            prev = recipe_cache[key]
            prev_ver = tuple(map(int, prev['version'].split('.')))
            if prev_ver > target_ver or prev['sequence'] >= target_seq:
                raise ValueError(
                    f'Channel {chosen} ({target}) already selects {prev["version"]} '
                    f'(sequence {prev["sequence"]}); refusing to downgrade or conflict with '
                    f'{plan["version"]} (sequence {target_seq}).'
                )


def _normalize_release_version(value):
    text = str(value or '').strip()
    if text.startswith('v'):
        text = text[1:]
    return checks.stable_version(text)


def promote_staged(
    version,
    target_channels,
    output,
    *,
    delivery_run_id=None,
    api=checks.gh,
    read=channels.read_public,
    inventory_fn=None,
    snapshot_fn=None,
    publish_fn=None,
    readback_fn=None,
    evidence_fn=None,
):
    """Promote an already-delivered release to selected channels using a fresh channels.json CAS."""
    normalized_version = _normalize_release_version(version)
    tag = 'v' + normalized_version
    selected_channels = parse_channels(target_channels, allow_default=False)
    get_inventory = inventory if inventory_fn is None else inventory_fn
    get_snapshot = catalog_snapshot if snapshot_fn is None else snapshot_fn
    do_publish = publish_catalog if publish_fn is None else publish_fn
    do_readback = public_readback if readback_fn is None else readback_fn

    assets = get_inventory(tag)
    if PLAN not in assets:
        raise ValueError(f'Release {tag} has no frozen {PLAN}; deliver it before staged promotion.')
    plan_raw = read_asset(asset(assets[PLAN]), limit=MAX_PLAN_BYTES, read=read)
    plan = validate_plan(channels.decode(plan_raw, limit=MAX_PLAN_BYTES))
    if plan['version'] != normalized_version or plan['tag'] != tag:
        raise ValueError(f'Frozen delivery plan on {tag} disagrees with requested version {normalized_version}.')
    plan_sha = digest(plan_raw)

    original = (
        evidence_fn(plan, plan_sha, delivery_run_id=delivery_run_id)
        if evidence_fn is not None
        else find_delivery_evidence(plan, plan_sha, delivery_run_id=delivery_run_id, api=api)
    )
    selections = original['targets']
    for target, selected in selections.items():
        recipe = bound_recipe(plan, target, selected['recipe'])
        promotion.check_public_smoke(selected.get('smoke'), selected.get('artifact'), recipe)
        if smoke_owner.public_recipe(selected['artifact'], target, read) != recipe:
            raise ValueError('Public recipe changed since its native smoke.')

    current_snapshot = get_snapshot()
    _check_staged_monotonicity(plan, selections, current_snapshot['catalog'], selected_channels, read=read)
    desired = promoted_catalog(
        plan, selections, target_channels=selected_channels, base_catalog=current_snapshot['catalog'],
    )
    commit = do_publish(
        plan, desired, api=api, target_channels=selected_channels, expected_sha256=current_snapshot['sha256'],
    )
    write(Path(output).with_name('channel-write.json'), {
        'status': 'committed', 'commit': commit, 'publisher': plan['publisher'],
        'version': plan['version'], 'revision': plan['revision'],
        'promotedChannels': list(selected_channels),
    })
    observed = do_readback(desired)
    includes_recommended = 'recommended' in selected_channels
    result = {
        'schemaVersion': 1, 'kind': 'hosted-application-delivery-result',
        'status': 'channels-promoted', 'publisher': plan['publisher'],
        'version': plan['version'], 'revision': plan['revision'], 'tag': plan['tag'],
        'sequence': plan['sequence'], 'planSha256': plan_sha,
        'promotedChannels': list(selected_channels),
        'delivery': original['delivery'],
        'promotion': {
            'id': checks.positive_id(os.environ['GITHUB_RUN_ID']),
            'attempt': checks.positive_id(os.environ['GITHUB_RUN_ATTEMPT']),
            'revision': os.environ['GITHUB_SHA'],
        },
        'catalogCommit': commit, 'publicReadback': observed, 'targets': selections,
        'legacyAdvertisement': 'pending' if includes_recommended else 'deferred-until-recommended',
        'installedPackageSmoke': original['installedPackageSmoke'],
    }
    write(output, result)
    return result


def complete(delivery, bridge, output):
    promoted_channels = (
        parse_channels(delivery['promotedChannels'])
        if 'promotedChannels' in delivery else None
    )
    requires_legacy = promoted_channels is None or 'recommended' in promoted_channels
    if (delivery.get('status') != 'channels-promoted'
            or not isinstance(delivery.get('targets'), dict) or not delivery['targets']
            or delivery.get('installedPackageSmoke', {}).get('status') != 'passed'):
        raise ValueError('Delivery remains open until all platform, wheel, channel and legacy gates pass.')
    if requires_legacy:
        if (not isinstance(bridge, dict) or bridge.get('advertised') is not True
                or bridge.get('tag') != delivery.get('tag') or bridge.get('source') != delivery.get('revision')
                or bridge.get('packageAssetsUnchanged') is not True or bridge.get('provenance') != 'hosted-composition'
                or set(bridge.get('targets', [])) != set(delivery.get('targets', {}))):
            raise ValueError('Delivery remains open until all platform, wheel, channel and legacy gates pass.')
        legacy_record = bridge
    else:
        deferred = {
            'advertised': False,
            'status': 'deferred-until-recommended',
            'promotedChannels': list(promoted_channels),
        }
        if bridge is None or bridge == deferred:
            legacy_record = deferred
        else:
            raise ValueError('Staged non-recommended delivery cannot record a legacy recommended advertisement.')
    result = {**delivery, 'status': 'delivered', 'legacyAdvertisement': legacy_record}
    write(output, result)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        channel_list = ', '.join(promoted_channels) if promoted_channels is not None else ', '.join(channels.CHANNELS)
        if requires_legacy:
            detail = (
                f'The original application smoke, every declared native package, ordinary channel '
                f'readback ({channel_list}) and legacy availability passed. Compatible public runtimes were reused.'
            )
        else:
            detail = (
                f'The original application smoke, every declared native package, and ordinary channel '
                f'readback passed for **{channel_list}**. Preview/Recommended promotion and legacy '
                'advertisement remain separate staged steps.'
            )
        with Path(summary).open('a') as stream:
            stream.write(f'## Amplifier {result["version"]} delivered\n\n'
                f'{detail}\n\n'
                'Installer journeys, broad nightly verification and live device adoption remain '
                'separate operations. No personal machine was used.\n\n'
                f'[Public release](https://github.com/{REPOSITORY}/releases/tag/{result["tag"]})\n')
    return result


def _write_promotion_outputs(github_output, result, *, include_release_identity=False):
    if github_output is None:
        return
    promoted_list = result['promotedChannels']
    with github_output.open('a') as output:
        if include_release_identity:
            output.write('version=' + result['version'] + '\n')
            output.write('revision=' + result['revision'] + '\n')
        output.write('promoted_channels=' + ','.join(promoted_list) + '\n')
        output.write('includes_recommended=' + ('true' if 'recommended' in promoted_list else 'false') + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='operation', required=True)
    resolved = commands.add_parser('resolve')
    resolved.add_argument('--output', type=Path, required=True)
    resolved.add_argument('--github-output', type=Path, required=True)
    resolved.add_argument('--channels', default=None,
                          help='Optional comma-separated release channels to validate early (or DELIVERY_CHANNELS)')
    frozen = commands.add_parser('plan')
    frozen.add_argument('--output', type=Path, required=True)
    frozen.add_argument('--github-output', type=Path, required=True)
    frozen.add_argument('--source-root', type=Path, required=True,
                        help='Separate immutable application checkout; delivery tools stay on current main')
    frozen.add_argument('--channels', default=None,
                        help='Optional comma-separated release channels to validate early (or DELIVERY_CHANNELS)')
    target = commands.add_parser('target')
    target.add_argument('--target', choices=smoke_owner.RUNNERS, required=True)
    target.add_argument('--plan', type=Path, required=True)
    target.add_argument('--output', type=Path, required=True)
    target.add_argument('--source-root', type=Path, required=True)
    smoke = commands.add_parser('smoke')
    smoke.add_argument('--target', choices=smoke_owner.RUNNERS, required=True)
    smoke.add_argument('--plan', type=Path, required=True)
    smoke.add_argument('--output', type=Path, required=True)
    promoted = commands.add_parser('promote')
    promoted.add_argument('--plan', type=Path, required=True)
    promoted.add_argument('--evidence', type=Path, required=True)
    promoted.add_argument('--output', type=Path, required=True)
    promoted.add_argument('--channels', default=None,
                          help='Comma-separated release channels to promote (default: experimental, or DELIVERY_CHANNELS)')
    promoted.add_argument('--github-output', type=Path, default=None)
    staged = commands.add_parser('promote-staged')
    staged.add_argument('--version', required=True,
                        help='Already-delivered release version to promote (e.g. 0.145.30 or v0.145.30)')
    staged.add_argument('--channels', required=True,
                        help='Comma-separated release channels to advance (e.g. preview or preview,recommended)')
    staged.add_argument('--delivery-run-id', type=int, default=None,
                        help='Optional original Deliver application release run ID (auto-discovered if omitted)')
    staged.add_argument('--output', type=Path, required=True)
    staged.add_argument('--github-output', type=Path, default=None)
    completed = commands.add_parser('complete')
    completed.add_argument('--delivery', type=Path, required=True)
    completed.add_argument('--bridge', type=Path, default=None)
    completed.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    trusted_tools()
    if args.operation == 'resolve':
        raw_channels = args.channels if args.channels is not None else os.environ.get('DELIVERY_CHANNELS')
        parse_channels(raw_channels)
        result = identity(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_EVENT_NAME'],
                          os.environ['GITHUB_REF'], read_json(os.environ['GITHUB_EVENT_PATH']))
        workflow_status = resolve_workflow_status(result, os.environ['GITHUB_EVENT_NAME'])
        written = dict(result)
        if workflow_status == 'deferred-for-runtime-refresh':
            written['deliveryStatus'] = workflow_status
            if os.environ.get('GITHUB_STEP_SUMMARY'):
                pub_id = result['publisher']['id']
                with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
                    summary.write(
                        f"## Automatic delivery deferred for runtime refresh (v{result['version']})\n\n"
                        f"`pyproject.toml` at `{result['revision']}` marks `{result['version']}` as requiring freshly "
                        'rebuilt native runtimes across all declared targets. No channel plan was frozen or modified.\n\n'
                        'Next step:\n\n'
                        f'```sh\npython scripts/refresh_runtimes.py --publication-run {pub_id} --deliver\n```\n'
                    )
        write(args.output, written)
        with args.github_output.open('a') as output:
            output.write('identity=' + json.dumps(result, separators=(',', ':')) + '\n')
            output.write('status=' + workflow_status + '\n')
            for key in ('revision', 'version'):
                if key in result:
                    output.write(key + '=' + result[key] + '\n')
    elif args.operation == 'plan':
        raw_channels = args.channels if args.channels is not None else os.environ.get('DELIVERY_CHANNELS')
        parse_channels(raw_channels)
        result = freeze_plan(
            json.loads(os.environ['DELIVERY_IDENTITY']), args.source_root, args.output,
            native_candidates_text=os.environ.get('DELIVERY_NATIVE_CANDIDATES', ''),
        )
        with args.github_output.open('a') as output:
            output.write('matrix=' + json.dumps({'include': [{'target': target, 'runner': smoke_owner.RUNNERS[target]}
                for target in sorted(result['targets'])]}, separators=(',', ':')) + '\n')
    elif args.operation == 'target':
        result = deliver_target(read_json(args.plan), args.target, args.output, root=args.source_root)
    elif args.operation == 'smoke':
        result = qualify_target(read_json(args.plan), args.target, args.output)
    elif args.operation == 'complete':
        bridge = read_json(args.bridge) if args.bridge is not None else None
        result = complete(read_json(args.delivery), bridge, args.output)
    elif args.operation == 'promote-staged':
        result = promote_staged(
            args.version, args.channels, args.output, delivery_run_id=args.delivery_run_id,
        )
        _write_promotion_outputs(args.github_output, result, include_release_identity=True)
    else:
        raw_channels = args.channels if args.channels is not None else os.environ.get('DELIVERY_CHANNELS')
        result = promote(read_json(args.plan), args.evidence, args.output, target_channels=raw_channels)
        _write_promotion_outputs(args.github_output, result)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
