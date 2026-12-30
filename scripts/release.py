"""Build/release checks for the immutable GitHub Releases application channel."""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
from email.parser import Parser
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile

VERSION = re.compile(r"\d+\.\d+\.\d+\Z")
RELEASE_SOURCE = "amplifier_web/release-source.json"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import public_client_guard


def run(*args, cwd=None):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f"Release command failed: {args[0]} {args[1]}")
    return result.stdout.strip()


def package_version(project, module):
    version = tomllib.loads(project)["project"]["version"]
    values = [ast.literal_eval(node.value) for node in ast.parse(module).body
              if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)]
    if not VERSION.fullmatch(version) or values != [version]:
        raise ValueError("Release requires matching stable versions in pyproject.toml and amplifier_web/__init__.py")
    return version


def version_at(root, ref=None):
    if ref:
        names = run("git", "ls-tree", "-r", "--name-only", ref, cwd=root).splitlines()
        public_client_guard.source(root, names=names, read=lambda name: subprocess.check_output(
            ["git", "show", f"{ref}:{name}"], cwd=root))
    else:
        public_client_guard.source(root)
    def read(path):
        return run("git", "show", f"{ref}:{path}", cwd=root) if ref else (root / path).read_text()
    return package_version(read("pyproject.toml"), read("amplifier_web/__init__.py"))


def notes_module(root):
    spec = importlib.util.spec_from_file_location('release_history', root / 'amplifier_web/release_notes.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def replace_version(text, field, old, new):
    pattern = rf'(?m)^([ \t]*{re.escape(field)}[ \t]*=[ \t]*)([\"\']){re.escape(old)}\2([ \t]*(?:#[^\n]*)?)$'
    updated, count = re.subn(pattern, lambda match: match[1] + match[2] + new + match[2] + match[3], text)
    if count != 1:
        raise ValueError(f'Expected one unambiguous {field} assignment; source left unchanged')
    return updated


def replace_runtime_refresh(text, version, *, defer=False):
    """Record or clear version-scoped runtime-refresh deferral in [tool.amplifier.release]."""
    section = re.search(r'(?ms)^\[tool\.amplifier\.release\][ \t]*\n.*?(?=^\[|\Z)', text)
    if section is None:
        if defer:
            raise ValueError('Deferring delivery for a runtime refresh requires a [tool.amplifier.release] table')
        return text
    block = section[0]
    target_value = f'{{ "{version}" = "required" }}' if defer else '{}'
    pattern = re.compile(r'(?m)^([ \t]*runtime_refresh[ \t]*=[ \t]*)\{[^\n]*\}([ \t]*(?:#[^\n]*)?)$')
    matches = list(pattern.finditer(block))
    if len(matches) > 1:
        raise ValueError('Expected one unambiguous runtime_refresh assignment; source left unchanged')
    if len(matches) == 1:
        updated_block = pattern.sub(rf'\g<1>{target_value}\2', block, count=1)
    elif defer:
        suffix = '' if block.endswith('\n') else '\n'
        updated_block = block + suffix + f'runtime_refresh = {target_value}\n'
    else:
        return text
    updated = text[:section.start()] + updated_block + text[section.end():]
    parsed = tomllib.loads(updated).get('tool', {}).get('amplifier', {}).get('release', {})
    recorded = parsed.get('runtime_refresh')
    expected = {version: 'required'} if defer else {}
    if recorded != expected:
        raise ValueError('Updated runtime_refresh policy did not parse cleanly; source left unchanged')
    return updated


def _normalize_requirement(text):
    try:
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name
        req = Requirement(str(text))
        req.name = canonicalize_name(req.name)
        return str(req)
    except Exception:
        return str(text).strip()


def _project_contract_from_pyproject(pyproject_text):
    project = tomllib.loads(pyproject_text).get('project') or {}
    opt = project.get('optional-dependencies') or {}
    return {
        'requiresPython': str(project.get('requires-python', '')).strip(),
        'dependencies': sorted(_normalize_requirement(item) for item in project.get('dependencies', ())),
        'optionalDependencies': {
            str(key): sorted(_normalize_requirement(item) for item in values)
            for key, values in sorted(opt.items())
        },
    }


def source_runtime_contract(root):
    """Compute the preliminary runtime-compatibility contract from a source checkout."""
    root = Path(root)
    contract = _project_contract_from_pyproject((root / 'pyproject.toml').read_text(encoding='utf-8'))
    worker = root / 'amplifier_web/runtime_deps/pyproject.toml'
    if worker.is_file():
        contract['workerSha256'] = hashlib.sha256(worker.read_bytes()).hexdigest()
    reach = root / 'components/reach.source.json'
    if reach.is_file():
        contract['reachSelectionSha256'] = hashlib.sha256(reach.read_bytes()).hexdigest()
    sandbox = root / 'components/sandbox-engines.source.json'
    if sandbox.is_file():
        contract['sandboxEnginesSelectionSha256'] = hashlib.sha256(sandbox.read_bytes()).hexdigest()
    return contract


def _git_output(root, *args):
    try:
        with subprocess.Popen(
            ['git', *args],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc:
            stdout, _ = proc.communicate()
            return stdout if proc.returncode == 0 else None
    except OSError:
        return None


def _git_show_bytes(root, ref, relpath):
    return _git_output(root, 'show', f'{ref}:{relpath}')


def source_runtime_contract_at(root, ref):
    """Compute the preliminary runtime-compatibility contract at an exact git ref."""
    pyproject_raw = _git_show_bytes(root, ref, 'pyproject.toml')
    if pyproject_raw is None:
        raise ValueError(f'Could not read pyproject.toml at {ref}')
    contract = _project_contract_from_pyproject(pyproject_raw.decode('utf-8'))
    for key, relpath in (
        ('workerSha256', 'amplifier_web/runtime_deps/pyproject.toml'),
        ('reachSelectionSha256', 'components/reach.source.json'),
        ('sandboxEnginesSelectionSha256', 'components/sandbox-engines.source.json'),
    ):
        raw = _git_show_bytes(root, ref, relpath)
        if raw is not None:
            contract[key] = hashlib.sha256(raw).hexdigest()
    return contract


def detect_runtime_refresh_reasons(root, previous_version):
    """Return runtime contract mismatches vs local tag v<previous_version>, or None if unavailable."""
    if not (Path(root) / '.git').exists():
        return None
    ref = f'refs/tags/v{previous_version}'
    if _git_output(root, 'rev-parse', '--verify', '--quiet', ref) is None:
        return None
    return runtime_contract_mismatches(source_runtime_contract(root), source_runtime_contract_at(root, ref))


def manifest_runtime_contract(manifest, *, pyproject_text, target=None):
    """Extract the promoted runtime's contract from its verified manifest and exact source pyproject."""
    if not isinstance(manifest, dict):
        raise ValueError('Promoted runtime manifest must be a JSON object')
    if not isinstance(pyproject_text, str) or not pyproject_text.strip():
        raise ValueError('Promoted runtime source pyproject.toml is required for contract verification')
    contract = _project_contract_from_pyproject(pyproject_text)
    bi = manifest.get('build_inputs')
    if not isinstance(bi, dict):
        raise ValueError('Promoted runtime manifest is missing build_inputs')
    reach = bi.get('reach')
    if isinstance(reach, dict) and isinstance(reach.get('selectionSha256'), str):
        contract['reachSelectionSha256'] = reach['selectionSha256']
    sandbox = bi.get('sandbox_engines')
    if isinstance(sandbox, dict) and isinstance(sandbox.get('selectionSha256'), str):
        contract['sandboxEnginesSelectionSha256'] = sandbox['selectionSha256']
    resolved_target = target or manifest.get('target')
    worker_path = None
    if isinstance(resolved_target, str):
        from amplifier_web.consumer_composition import site_packages
        worker_path = site_packages(resolved_target) + '/amplifier_web/runtime_deps/pyproject.toml'
    files = manifest.get('files')
    if not isinstance(files, list):
        raise ValueError('Promoted runtime manifest is missing files inventory')
    for row in files:
        if not isinstance(row, dict):
            continue
        path = str(row.get('path', ''))
        matched = (path == worker_path) if worker_path else path.endswith('/amplifier_web/runtime_deps/pyproject.toml')
        if matched:
            if isinstance(row.get('sha256'), str):
                contract['workerSha256'] = row['sha256']
            break
    return contract


def runtime_contract_mismatches(candidate_contract, promoted_contract):
    """Return human-readable reasons where candidate_contract cannot reuse promoted_contract."""
    labels = (
        ('reachSelectionSha256', 'components/reach.source.json'),
        ('sandboxEnginesSelectionSha256', 'components/sandbox-engines.source.json'),
        ('workerSha256', 'amplifier_web/runtime_deps/pyproject.toml'),
        ('requiresPython', 'pyproject.toml [project].requires-python'),
        ('dependencies', 'pyproject.toml [project].dependencies'),
        ('optionalDependencies', 'pyproject.toml [project.optional-dependencies]'),
    )
    reasons = []
    for key, label in labels:
        if key not in candidate_contract and key not in promoted_contract:
            continue
        if candidate_contract.get(key) != promoted_contract.get(key):
            reasons.append(f'{key} ({label})')
    return reasons


def runtime_refresh_required(pyproject_text, version):
    """Return True when the published source requires fresh native runtimes for exact version."""
    policy = tomllib.loads(pyproject_text).get('tool', {}).get('amplifier', {}).get('release', {})
    if 'runtime_refresh' not in policy:
        return False
    recorded = policy['runtime_refresh']
    if not isinstance(recorded, dict):
        raise ValueError('runtime_refresh in pyproject.toml must be a table of versions and decisions')
    for key, value in recorded.items():
        if not isinstance(key, str) or not VERSION.fullmatch(key):
            raise ValueError(f'runtime_refresh key is not a stable version: {key!r}')
        if value != 'required':
            raise ValueError(f'Unsupported runtime_refresh policy for {key}: {value!r}')
    return recorded.get(version) == 'required'


def prepare(root, version, notes_file, build=False, *, defer_runtime_refresh=False):
    """Prepare local candidate files; no dependency installation or publication."""
    public_client_guard.source(root, validate_assets=not build)
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError('Choose a stable release version')
    names = ['pyproject.toml', 'amplifier_web/__init__.py', 'uv.lock', 'amplifier_web/release-notes.json']
    original = {name: (root / name).read_text() for name in names}
    old = package_version(original[names[0]], original[names[1]])
    if tuple(map(int, version.split('.'))) < tuple(map(int, old.split('.'))):
        raise ValueError('Release preparation cannot downgrade the current version')
    if tomllib.loads(original[names[0]])['project'].get('name') != 'amplifier-unified':
        raise ValueError('Release preparation requires the amplifier-unified project')
    tomllib.loads(original['uv.lock'])

    # Update only the local root package, never an unrelated dependency with
    # the same version. Keep comments and all other manifest bytes unchanged.
    blocks = list(re.finditer(r'(?ms)^\[\[package\]\][ \t]*\n.*?(?=^\[\[package\]\]|\Z)', original['uv.lock']))
    roots = [block for block in blocks if (row := tomllib.loads(block[0])['package'][0]).get('name') == 'amplifier-unified'
             and row.get('source') in ({'editable': '.'}, {'virtual': '.'})]
    if len(roots) != 1 or tomllib.loads(roots[0][0])['package'][0].get('version') != old:
        raise ValueError('Release requires one local uv.lock root matching the package version')
    project = re.search(r'(?ms)^\[project\][ \t]*\n.*?(?=^\[|\Z)', original[names[0]])
    if project is None:
        raise ValueError('Release preparation requires an explicit project table')
    updated = dict(original)
    for name, block in ((names[0], project), ('uv.lock', roots[0])):
        updated[name] = original[name][:block.start()] + replace_version(block[0], 'version', old, version) + original[name][block.end():]
    detected_reasons = [] if defer_runtime_refresh else (detect_runtime_refresh_reasons(root, old) or [])
    effective_defer = defer_runtime_refresh or bool(detected_reasons)
    updated[names[0]] = replace_runtime_refresh(updated[names[0]], version, defer=effective_defer)
    updated[names[1]] = replace_version(original[names[1]], '__version__', old, version)

    validator = notes_module(root)
    history = json.loads(original[names[3]])
    validator.parse(original[names[3]])
    entry = json.loads(notes_file.read_text())
    if not isinstance(entry, dict) or entry.get('version') != version:
        raise ValueError('Authored notes must be one release entry for the chosen version')
    existing = next((item for item in history['releases'] if item['version'] == version), None)
    if 'date' not in entry:
        # Keep retries stable across UTC midnight, including old undated entries.
        # A new entry records its UTC cut day, not a claim about publication time.
        if existing is None:
            entry['date'] = datetime.now(timezone.utc).date().isoformat()
        elif 'date' in existing:
            entry['date'] = existing['date']
    if existing is not None and existing != entry:
        raise ValueError('Different notes already exist for this version; review them explicitly')
    if existing is None:
        history['releases'].insert(0, entry)
    retained = validator.retain(history['releases'], expected=version)
    if existing is None or retained != history['releases']:
        updated[names[3]] = validator.serialize(retained)
    validator.parse(updated[names[3]], version)

    from historical_web_layout import build_command
    command = build_command(root)
    changed = [name for name in names if updated[name] != original[name]]
    for name in changed:
        (root / name).write_text(updated[name])
    result = {'version': version, 'changedFiles': changed, 'buildCommand': command, 'buildStatus': 'not-run'}
    if detected_reasons:
        result['runtimeRefresh'] = {
            'required': True,
            'autoDetected': True,
            'comparedTo': f'v{old}',
            'reasons': detected_reasons,
        }
    if build:
        started = time.monotonic()
        completed = subprocess.run(command, cwd=root)
        if completed.returncode:
            raise ValueError(f'Frontend build failed (exit {completed.returncode}); prepared metadata retained. Fix the build issue and rerun the build command.')
        identity = json.loads((root / 'amplifier_web/static/build.json').read_text())
        if (root / 'components/web-client.source.json').is_file():
            # Client versions are independent. Verify its selected source and
            # built artifact, rather than restamping it with the host version.
            from web_client_build import verify
            verify(root)
        elif identity.get('version') != version:
            raise ValueError('Built frontend version does not match the prepared candidate')
        result.update(buildStatus='passed', build=identity, buildSeconds=round(time.monotonic() - started, 3))
    result['nextSteps'] = ([] if build else [
        'Run buildCommand once in the owned prepared test environment; retain its generated assets.'
    ]) + ([
        f'Runtime contract changed relative to v{old} ({", ".join(detected_reasons)}); '
        f'recorded runtime_refresh = {{ "{version}" = "required" }} automatically. '
        'After release.yml publishes the source release, run scripts/refresh_runtimes.py to build and promote fresh native runtimes.'
    ] if detected_reasons else []) + [
        'Run uv sync --locked --dry-run --group dev --group artifacts in that environment; '
        'this checks lock consistency, not that all optional packages are installed.',
        'Commit the prepared metadata and generated assets in the change PR where practical; push early. '
        'Include the version rationale, authored notes and affected validation.',
        'While required CI runs, review remaining integration, version, notes and generated-output risks. '
        'Reuse independent feature review; merge the exact reviewed head through repository protections.',
        'After merge, release.yml publishes automatically; post-release.yml verifies the published package. '
        'Record those results without repeating unchanged checks. Live adoption is separate.'
    ]
    result['guidance'] = 'docs/validation/release-qualification.md#preparing-a-version-change'
    return result


def import_dates(root, releases_file, expected_notes_sha256):
    """Offline, date-only backfill from a saved GitHub releases API array."""
    path = root / 'amplifier_web/release-notes.json'
    if path.is_symlink():
        raise ValueError('Release notes destination must not be a link')
    original = path.read_bytes()
    before_hash = hashlib.sha256(original).hexdigest()
    if expected_notes_sha256 != before_hash:
        raise ValueError('Release notes changed; inspect the source hash before importing dates')
    validator = notes_module(root)
    validator.parse(original.decode('utf-8'), version_at(root))
    history = json.loads(original)
    raw = releases_file.read_bytes()
    releases = json.loads(raw)
    if not isinstance(releases, list) or not releases:
        raise ValueError('Expected a nonempty GitHub releases API array')
    dates = {}
    for row in releases:
        if (not isinstance(row, dict) or not isinstance(row.get('tag_name'), str)
                or type(row.get('draft')) is not bool or type(row.get('prerelease')) is not bool):
            raise ValueError('Invalid GitHub release metadata')
        tag = row['tag_name']
        if row['draft'] or row['prerelease'] or not re.fullmatch(r'v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', tag):
            continue
        published = row.get('published_at')
        if not isinstance(published, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', published):
            raise ValueError('Stable GitHub release requires a UTC published_at timestamp')
        day = datetime.strptime(published, '%Y-%m-%dT%H:%M:%SZ').date().isoformat()
        number = tag.removeprefix('v')
        if number in dates:
            raise ValueError('Ambiguous GitHub releases for the same stable version')
        dates[number] = day
    added = []
    for row in history['releases']:
        if 'date' not in row and row['version'] in dates:
            row['date'] = dates[row['version']]
            added.append(row['version'])
    # Do not run retention: importing metadata must not remove any history.
    updated = validator.serialize(history['releases']).encode('utf-8') if added else original
    validator.parse(updated.decode('utf-8'), version_at(root))
    if json.loads(updated) != history:
        raise ValueError('Date import would change other release metadata')
    if path.read_bytes() != original:
        raise ValueError('Release notes changed during import; source left unchanged')
    if updated != original:
        path.write_bytes(updated)
    if path.read_bytes() != updated:
        raise ValueError('Release date import readback differs')
    return {'addedDates': len(added), 'addedVersions': added,
            'undatedVersions': [row['version'] for row in history['releases'] if 'date' not in row],
            'releaseCount': len(history['releases']), 'bytes': len(updated),
            'beforeSha256': before_hash, 'afterSha256': hashlib.sha256(updated).hexdigest(),
            'inputSha256': hashlib.sha256(raw).hexdigest()}


def plan(root, selected_revision=None, *, fetch_tag=False):
    if selected_revision:
        if not re.fullmatch(r'[0-9a-f]{40}', selected_revision):
            raise ValueError('Select a full immutable commit SHA, not a branch or abbreviated revision')
        try:
            if run('git', 'rev-parse', selected_revision+'^{commit}', cwd=root) != selected_revision:
                raise ValueError('Not a commit object')
            run('git', 'merge-base', '--is-ancestor', selected_revision, 'HEAD', cwd=root)
        except ValueError:
            raise ValueError('The selected release commit must be an ancestor of the checked-out main commit') from None
    version = version_at(root, selected_revision)
    tag = "v" + version
    # Ordinary publication needs only the selected tree and its exact version
    # tag, not every historical tree/tag. Remote errors remain release failures.
    if fetch_tag and run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, cwd=root):
        depth = ['--depth=1'] if run('git', 'rev-parse', '--is-shallow-repository', cwd=root) == 'true' else []
        run('git', 'fetch', '--no-tags', *depth, 'origin',
            f'refs/tags/{tag}:refs/tags/{tag}', cwd=root)
    tags = run("git", "tag", "--list", tag, cwd=root).splitlines()
    revision = selected_revision or run("git", "rev-parse", "HEAD", cwd=root)
    if tags:
        tagged_revision = run("git", "rev-parse", tag + "^{commit}", cwd=root)
        if version_at(root, tagged_revision) != version:
            raise ValueError("Existing immutable release tag does not match its package version")
        if tagged_revision != revision:
            raise ValueError(
                "Existing immutable release tag does not match the selected commit. "
                "Increment the package version to release this commit, or select the "
                "original tagged commit to resume that release."
            )
    return {"version": version, "tag": tag, "revision": revision, "existing_tag": bool(tags)}


def verify_frontend(root, names, read, label):
    """Both release formats carry the complete, already-built frontend."""
    prefix = "amplifier_web/static/"
    files = {path.relative_to(root).as_posix(): path
             for path in (root / prefix).rglob("*") if path.is_file()}
    index_name = prefix + "index.html"
    # Preserve archive order so the compressed sdist can be verified in one pass.
    packaged = dict.fromkeys(name for name in names if name.startswith(prefix) and not name.endswith("/"))
    if index_name not in files or packaged.keys() != files.keys():
        raise ValueError(label + " frontend file list differs from validated assets")
    for name in packaged:
        content = read(name)
        if content != files[name].read_bytes():
            raise ValueError(label + " does not contain the validated frontend bytes: " + name)
        if name == index_name:
            index = content
    for asset in re.findall(r'(?:src|href)=["\'](/assets/[^"\']+)["\']', index.decode()):
        if prefix.rstrip("/") + asset not in packaged:
            raise ValueError(label + " frontend references a missing asset")


def source_record_bytes(root, repository, revision, version):
    """Source facts, never publication proof; old candidates remain unstamped."""
    public_client_guard.source(root)
    current = run('git', 'rev-parse', 'HEAD', cwd=root)
    selected = revision or current
    if not isinstance(selected, str) or not re.fullmatch(r'[0-9a-f]{40}', selected):
        raise ValueError('Source record requires a full selected commit SHA')
    if selected != current:
        raise ValueError('Source record does not match the selected checkout')
    # Only the selected commit can opt into the new packaging contract.
    project = run('git', 'show', selected + ':pyproject.toml', cwd=root)
    build = tomllib.loads(project).get('tool', {}).get('hatch', {}).get('build', {})
    if '/' + RELEASE_SOURCE not in build.get('artifacts', []):
        return None
    if not isinstance(repository, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Source record requires the selected release repository')
    if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Source record requires a full selected commit SHA')
    if version_at(root) != version:
        raise ValueError('Source record does not match the selected checkout')
    run('git', 'diff', '--exit-code', 'HEAD', '--', cwd=root)
    if run('git', 'ls-files', '--others', '--exclude-standard', cwd=root):
        raise ValueError('Source record requires a clean candidate without untracked inputs')
    value = {'schema': 1, 'repository': repository, 'revision': revision, 'version': version}
    return (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()


def stage_source(root, repository, revision, version):
    """Stage generated package facts after the workflow verifies its candidate."""
    data = source_record_bytes(root, repository, revision, version)
    path = root / RELEASE_SOURCE
    if path.is_symlink():
        raise ValueError('Source record destination must not be a link')
    if data is None:
        if path.exists():
            raise ValueError('Historical candidate cannot carry a source record')
        return {'staged': False, 'reason': 'candidate predates source-record packaging'}
    path.write_bytes(data)
    return {'staged': True, 'path': RELEASE_SOURCE}


def verify_source_record(names, read, expected, label):
    count = names.count(RELEASE_SOURCE)
    if expected is None:
        if count:
            raise ValueError(label + ' unexpectedly carries a source record for a historical candidate')
    elif count != 1 or read(RELEASE_SOURCE) != expected:
        raise ValueError(label + ' source record does not match the selected candidate')


def common_application(root, dist, version, revision, *, create=False):
    """One common app from the qualified wheel; historical inputs stay unchanged."""
    if not (root / 'amplifier_web/consumer_composition.py').is_file():
        return []
    sys.path.insert(0, str(root))
    from amplifier_web.consumer_composition import package_application, verify_application
    wheel = dist / f'amplifier_unified-{version}-py3-none-any.whl'
    path = dist / f'amplifier-application-{version}.zip'
    if create and not path.exists() and not path.is_symlink():
        package_application(wheel, path, version=version, revision=revision)
    verify_application(wheel, path, version=version, revision=revision)
    return [path]


def verify_dist(root, dist, expected, repository=None, revision=None):
    if version_at(root) != expected:
        raise ValueError("Checkout version changed during release")
    notes = release_notes(root, expected)
    source_record = source_record_bytes(root, repository, revision, expected)
    wheels = list(dist.glob("*.whl"))
    sources = list(dist.glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        raise ValueError("Release requires exactly one wheel and one source archive")
    with zipfile.ZipFile(wheels[0]) as archive:
        names = archive.namelist()
        reject_ci_checkouts(names)
        verify_source_record(names, archive.read, source_record, 'Wheel')
        public_client_guard.policy.reject_archive(names, archive.read)
        metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
        info = Parser().parsestr(archive.read(metadata[0]).decode()) if len(metadata) == 1 else {}
        if info.get("Name") != "amplifier-unified" or info.get("Version") != expected:
            raise ValueError("Wheel metadata does not match release version")
        verify_frontend(root, names, archive.read, "Wheel")
        files = [path for path in (root / "amplifier_web").rglob("*")
                 if path.is_file() and not path.is_relative_to(root / "amplifier_web/static")
                 and (path.suffix in {".py", ".js"} or path.name == 'release-notes.json'
                                       or path.is_relative_to(root / "amplifier_web/runtime_deps"))
                 and "__pycache__" not in path.parts and path.suffix != ".pyc"]
        for path in files:
            relative = path.relative_to(root).as_posix()
            if relative not in names or archive.read(relative) != path.read_bytes():
                raise ValueError("Wheel does not contain the validated source/assets: " + relative)
    with tarfile.open(sources[0]) as archive:
        names = archive.getnames()
        reject_ci_checkouts(names)
        prefix = names[0].split("/", 1)[0] + "/"
        verify_source_record([entry.name.removeprefix(prefix) for entry in archive.getmembers() if entry.isfile()],
                             lambda name: archive.extractfile(prefix + name).read(), source_record, 'Source archive')
        public_client_guard.policy.reject_archive(
            [entry.name.removeprefix(prefix) for entry in archive.getmembers() if entry.isfile()],
            lambda name: archive.extractfile(prefix + name).read())
        project = archive.extractfile(prefix + "pyproject.toml").read().decode()
        module = archive.extractfile(prefix + "amplifier_web/__init__.py").read().decode()
        if package_version(project, module) != expected:
            raise ValueError("Source archive does not match release version")
        if notes and archive.extractfile(prefix + 'amplifier_web/release-notes.json').read() != (root / 'amplifier_web/release-notes.json').read_bytes():
            raise ValueError('Source archive does not contain validated release notes')
        verify_frontend(root, [entry.name.removeprefix(prefix) for entry in archive.getmembers() if entry.isfile()],
                        lambda name: archive.extractfile(prefix + name).read(), "Source archive")
    common = common_application(root, dist, expected, revision, create=True)
    (dist / "SHA256SUMS").write_text("".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in [*wheels, *sources, *common]))


def reject_ci_checkouts(names):
    """CI dependencies are test inputs, never application distribution files."""
    for name in names:
        if '.ci' in PurePosixPath(name.replace('\\', '/')).parts:
            raise ValueError('Distribution contains a CI checkout: ' + name)


def release_notes(root, expected):
    path = root / 'amplifier_web/release_notes.py'
    # Rerunning an immutable historical tag must still use its original assets.
    if not path.exists() and tuple(map(int, expected.split('.'))) <= (0, 11, 2):
        return None
    if not path.is_file():
        raise ValueError('Release notes module is required')
    module = notes_module(root)
    entries = module.parse((root / 'amplifier_web/release-notes.json').read_text(encoding='utf-8'), expected)
    return module.markdown(entries, expected)


def consumer_assets(root, dist, version, revision):
    """Require the selected consumer producer's original Windows bytes.

    Historical checkouts without this producer keep their original asset set.
    An unsigned executable is not Authenticode/SmartScreen or browser trust.
    """
    producer = root / "scripts/windows_consumer_release.py"
    if not producer.is_file():
        return []
    if (root / 'scripts/platform_release.py').is_file():
        sys.path.insert(0, str(root / 'scripts'))
        from consumer_release_handoff import independent_platforms
        if independent_platforms(root):
            return []  # Complete Windows assets arrive only through their own ready platform.
    receipt = dist / 'complete-hosts.json'
    if receipt.is_file():
        # complete_host_assets already revalidated this original Setup, command,
        # compiler and Defender evidence. Never run the legacy wheel verifier or
        # replace the same public Setup names with its online installer.
        from consumer_release_handoff import load
        if any(row.get('target') == 'windows-x86_64' for row in load(receipt).get('hosts', [])):
            if load(dist / 'windows-consumer-plan.json').get('kind') != 'windows-consumer-packaged':
                raise ValueError('Complete Windows delivery cannot use legacy online setup')
            return []
    value = json.loads(run(sys.executable, str(producer), "verify",
                           "--wheel", str(next(dist.glob("*.whl"))),
                           "--revision", revision, "--version", version,
                           "--output", str(dist), cwd=root))
    setup = f"AmplifierUnifiedSetup-{version}-windows-x64.exe"
    rest = ["windows-consumer-plan.json", "windows-consumer-release.json", "WINDOWS_SHA256SUMS"]
    # Selected sources from before the version-less copy keep their original set.
    for expected in ([setup, "AmplifierUnifiedSetup-windows-x64.exe", *rest], [setup, *rest]):
        if isinstance(value, list) and value == [str(dist / name) for name in expected]:
            return [dist / name for name in expected]
    raise ValueError("Consumer publisher received an unexpected asset set.")


def complete_host_assets(root, dist, version, revision):
    """Keep required original native updates in the same immutable release."""
    owner = root / 'scripts/consumer_release_assets.py'
    if not owner.is_file():
        policy = tomllib.loads((root / 'pyproject.toml').read_text()).get('tool', {}).get('amplifier', {}).get('release', {})
        if policy.get('native_delivery') or policy.get('native_targets'):
            raise ValueError('Required native delivery owner is missing from the selected source')
        return []  # Historical source retains its original assets.
    sys.path.insert(0, str(root / 'scripts'))
    from consumer_release_handoff import require_delivery
    require_delivery(root, dist)
    # Publisher tooling may advance while the selected release stays immutable.
    # Keep source/worker checks bound to root; use this publisher's reader.
    owner = Path(__file__).resolve().with_name('consumer_release_assets.py')
    spec = importlib.util.spec_from_file_location('complete_release_assets', owner)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paths = module.verify(dist, version=version, revision=revision, root=root)
    if (root / 'scripts/platform_release.py').is_file():
        from consumer_release_handoff import independent_platforms
        if independent_platforms(root):
            from platform_release import platform_assets
            return platform_assets(root, dist, paths, version, revision)
    # verify_dist owns the fresh wheel/sdist base. Native entries come afterward.
    with (dist / 'SHA256SUMS').open('a') as sums:
        for path in paths:
            sums.write(f"{module.sha(path)}  {path.name}\n")
    return paths


def newer_published(releases, tag):
    """A stable public release has a higher version than this tag."""
    return any(VERSION.fullmatch(item["tagName"].removeprefix("v"))
               and tuple(map(int, item["tagName"].removeprefix("v").split("."))) > tuple(map(int, tag[1:].split(".")))
               and not item["isDraft"] and not item.get("isPrerelease") for item in releases)


# docs/UPDATES.md, "Update floor". upgrade_probe_checks.py runs that version's probe.
UPDATE_FLOOR = '0.137.5'
LATEST_PROMOTIONS = ('pre-floor-updaters-restored', 'pre-floor-updaters-retired')


def require_latest_promotion(root, version):
    """Refuse to move GitHub's "latest" marker without its recorded decision.

    The marker stays on the compatibility bridge: every updater before the
    update floor finds its update there. An independent release never moves
    it. Every other publication of the newest version does. The selected
    source must then record the decision for exactly that version, so a
    decision for one release does not pass to a later one.
    """
    policy = tomllib.loads((root / 'pyproject.toml').read_text()).get('tool', {}).get('amplifier', {}).get('release', {})
    recorded = policy.get('latest_promotion', {})
    if not isinstance(recorded, dict):
        problem = 'latest_promotion in pyproject.toml is not a table of versions and decisions'
    elif version not in recorded:
        problem = f'pyproject.toml records no decision for {version}'
    elif recorded[version] in LATEST_PROMOTIONS:
        return recorded[version]
    else:
        problem = f'the decision that pyproject.toml records for {version} is not one of the two below'
    restored, retired = LATEST_PROMOTIONS
    raise ValueError(
        f'Refusing to publish v{version}: it would move GitHub\'s "latest" marker to this release, and {problem}.\n'
        f'The marker is kept on the compatibility bridge: every updater before {UPDATE_FLOOR} finds its update '
        f'through it, and a release after {UPDATE_FLOOR} does not carry what only those updaters need. '
        'To let this release take the marker, choose one:\n'
        f'  1. Restore and qualify in this release what updaters before {UPDATE_FLOOR} need. Record "{restored}".\n'
        f'  2. Retire support for updaters before {UPDATE_FLOOR}. Record "{retired}".\n'
        'Record the decision in the released source, in a reviewed change, in the [tool.amplifier.release] '
        'table of pyproject.toml:\n'
        f'  latest_promotion = {{ "{version}" = "<decision>" }}\n'
        'An ordinary release (independent_platforms = true) never moves the marker and needs no decision.\n'
        f'See "Update floor: {UPDATE_FLOOR}" in docs/UPDATES.md. This run has changed nothing on GitHub.')


def composition_source(root):
    """The selected source, not the publisher's checkout, chooses delivery."""
    return (root / 'amplifier_web/consumer_composition.py').is_file()


def require_channel_transition(root, repository, tag, revision, dist, native):
    """Legacy advertisements require a complete bridge and public channels.

    Full-form delivery remains readable by the old stable launchers. Public
    Recommended entries already carry their ordinary package-smoke gate; verify
    their exact small metadata and GitHub asset digests without downloading the
    same native runtimes again. Runtime transition admission belongs to the app.
    """
    from consumer_release_handoff import delivery_policy, load
    from amplifier_web import release_channels as channels
    from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES
    from urllib.parse import urlsplit

    targets, independent = delivery_policy(root)
    receipt_path = dist / 'complete-hosts.json'
    if not independent or not targets or not receipt_path.is_file():
        raise ValueError('Legacy advertisement requires complete original native delivery for every declared target')
    receipt = load(receipt_path)
    if (receipt.get('version') != tag[1:] or receipt.get('source') != revision
            or {row.get('target') for row in receipt.get('hosts', [])} != targets
            or receipt.get('nativeDelivery', {}).get('kind') != 'runtime-update'):
        raise ValueError('Legacy advertisement requires complete original native delivery for every declared target')
    names = {p.name for p in native}
    for row in receipt['hosts']:
        if row['archive'] not in names or row['manifest'] not in names:
            raise ValueError('The complete legacy delivery is missing original verified files')
        if 'composition' in load(dist / row['manifest'], limit=MAX_MANIFEST_BYTES):
            raise ValueError('Old launchers require full-form delivery, not a composed payload receipt')

    # Capture the catalog once. No target may resolve against a different
    # moving channel selection during this publication.
    metadata = {channels.CATALOG_URL: channels.read_public(channels.CATALOG_URL)}
    def read(url):
        if url not in metadata:
            metadata[url] = channels.read_public(url)
        return metadata[url]

    published, sources = {}, {}
    for target in sorted(targets):
        selection = channels.resolve('recommended', platform_target=target, read=read)
        recipe = selection['recipe']
        if tuple(map(int, recipe['version'].split('.'))) < tuple(map(int, tag[1:].split('.'))):
            raise ValueError('Recommended does not yet cover this application on every declared target')
        recipe_tag = 'v' + recipe['version']
        if recipe_tag not in sources:
            remote = run('git', 'ls-remote', 'origin', 'refs/tags/' + recipe_tag,
                         'refs/tags/' + recipe_tag + '^{}', cwd=root)
            rows = [line.split() for line in remote.splitlines()]
            sources[recipe_tag] = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                                      rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
        if sources[recipe_tag] != recipe['revision'] or (recipe_tag == tag and recipe['revision'] != revision):
            raise ValueError('Recommended recipe differs from its immutable application source')
        for artifact in [selection['artifact'], *(recipe[key] for key in channels.FILES)]:
            parts = urlsplit(artifact['url']).path.split('/')
            asset_tag, name = parts[-2:]
            if asset_tag not in published:
                release = json.loads(run('gh', 'api', f'repos/{repository}/releases/tags/{asset_tag}'))
                if (release.get('tag_name') != asset_tag or release.get('draft') is not False
                        or release.get('prerelease') is not False):
                    raise ValueError('Recommended contains an unavailable public release')
                assets = release.get('assets', [])
                if (not isinstance(assets, list) or len(assets) > 100
                        or any(not isinstance(a, dict) or not isinstance(a.get('name'), str) for a in assets)
                        or len({a['name'] for a in assets}) != len(assets)):
                    raise ValueError('Recommended contains an invalid public asset inventory')
                published[asset_tag] = {a['name']: a for a in assets}
            asset = published[asset_tag].get(name, {})
            if (asset.get('size') != artifact['size'] or asset.get('digest') != 'sha256:' + artifact['sha256']
                    or asset.get('browser_download_url') != artifact['url'] or asset.get('state') != 'uploaded'):
                raise ValueError('Recommended public package availability or exact bytes are unconfirmed')


def advertise(root, repository, tag, revision, dist):
    """Offer verified public bytes to old readers; never upload package bytes."""
    if (repository != 'microsoft/amplifier-unified' or tag != 'v' + version_at(root)
            or not re.fullmatch(r'[0-9a-f]{40}', revision)
            or run('git', 'rev-parse', 'HEAD', cwd=root) != revision
            or not composition_source(root)):
        raise ValueError('Advertisement requires the exact composition-capable release source')
    from platform_release import advertise as advertise_public, application_asset
    from types import SimpleNamespace
    remote = run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}', cwd=root)
    rows = [line.split() for line in remote.splitlines()]
    resolved = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                    rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
    if resolved != revision:
        raise ValueError('Advertised release tag differs from the selected source')
    common = common_application(root, dist, tag[1:], revision)
    native = complete_host_assets(root, dist, tag[1:], revision)
    require_channel_transition(root, repository, tag, revision, dist, native)
    application = application_asset(root, dist, tag[1:], revision)
    removed = advertise_public(root, repository, tag, revision, dist, owner=SimpleNamespace(run=run),
                               paths=[*application, *common, *native])
    return {'advertised': True, 'tag': tag, 'source': revision, 'packageAssetsUnchanged': True,
            'supersededAdvertisementsRemoved': removed}


def composed_original_documents(repository, artifact, dist):
    """Read small original Actions evidence, never a caller-authored smoke pass."""
    from amplifier_web import consumer_bundles as bundles, release_channels as channels
    from post_release_checks import positive_id
    import stat

    limit = 32 * 1024 * 1024
    expected = {'target.json', 'composition.json', 'archive.json', 'recipe.json',
                'manifest.json', 'publication.json', 'smoke.json'}
    identity = positive_id(artifact.get('id'))
    if (artifact.get('expired') is not False or type(artifact.get('size_in_bytes')) is not int
            or not 0 < artifact['size_in_bytes'] <= limit
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', str(artifact.get('digest')))):
        raise ValueError('The original native delivery evidence is unavailable or unbound')
    folder = dist / 'originals'
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / f'{identity}.zip'
    if not archive.exists() and not archive.is_symlink():
        with archive.open('xb') as output:
            subprocess.run(['gh', 'api', f'repos/{repository}/actions/artifacts/{identity}/zip'],
                           stdout=output, check=True, timeout=120)
    if (bundles._regular(archive).st_size != artifact['size_in_bytes']
            or bundles._digest(archive) != artifact['digest'][7:]):
        raise ValueError('Original delivery evidence differs from GitHub; inspect before retry')
    with zipfile.ZipFile(archive) as package:
        rows = package.infolist()
        if (len(rows) != len(expected) or {row.filename for row in rows} != expected
                or sum(row.file_size for row in rows) > limit
                or any(row.is_dir() or stat.S_IFMT(row.external_attr >> 16) not in (0, stat.S_IFREG)
                       or row.file_size > bundles.MAX_MANIFEST_BYTES for row in rows)):
            raise ValueError('Original delivery evidence has an unexpected shape')
        return {row.filename: package.read(row) for row in rows}


def advertise_composed(root, repository, tag, revision, dist, delivery):
    """Expose complete composed payloads after their exact hosted native checks.

    This is distinct provenance, not a claim that the retained runtime's native
    producer built the new application. Only finite original evidence and public
    metadata are fetched; the native jobs already sealed and tested the payloads.
    """
    # Recovery runs this accepted tool by absolute path with the immutable
    # application checkout as CWD. Resolve code from the tool's own checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from types import SimpleNamespace
    from amplifier_web import consumer_bundles as bundles, consumer_composition as composition
    from amplifier_web import release_availability as availability, release_channels as channels
    from consumer_release_handoff import delivery_policy, load
    from scripts import post_release_checks as checks, release_delivery as delivery_owner
    import platform_release as platform

    if (repository != checks.REPOSITORY or tag != 'v' + version_at(root)
            or not re.fullmatch(r'[a-f0-9]{40}', str(revision))
            or run('git', 'rev-parse', 'HEAD', cwd=root) != revision or not composition_source(root)):
        raise ValueError('Composed advertisement requires the exact published source')
    targets, independent = delivery_policy(root)
    if not independent or targets != availability.TARGETS:
        raise ValueError('Composed advertisement requires all six declared native targets')
    record = load(delivery)
    if (record.get('schemaVersion') != 1 or record.get('kind') != 'hosted-application-delivery-result'
            or record.get('status') != 'channels-promoted' or record.get('version') != tag[1:]
            or record.get('revision') != revision or record.get('tag') != tag
            or not isinstance(record.get('targets'), dict) or set(record['targets']) != targets):
        raise ValueError('Composed advertisement requires complete promoted delivery evidence')
    remote = run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}', cwd=root)
    rows = [line.split() for line in remote.splitlines()]
    source = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                  rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
    if source != revision:
        raise ValueError('Composed advertisement tag differs from the selected source')

    publisher = record.get('publisher', {})
    publisher_id, publisher_attempt = (checks.positive_id(publisher.get(key)) for key in ('id', 'attempt'))
    original = checks.gh('api', f'repos/{repository}/actions/runs/{publisher_id}/attempts/{publisher_attempt}')
    checks.verify_publication_run(original, repository, publisher_id, publisher_attempt)
    if (original['head_sha'] != revision
            or checks.publication_status(original, checks.publisher_jobs(repository, original)) != 'published'):
        raise ValueError('The original publisher did not publish this source')
    native = record.get('delivery', {})
    native_id, native_attempt = (checks.positive_id(native.get(key)) for key in ('id', 'attempt'))
    native_run = checks.gh('api', f'repos/{repository}/actions/runs/{native_id}')
    workflow = '.github/workflows/release-delivery.yml'
    if (native_run.get('id') != native_id or native_run.get('run_attempt') != native_attempt
            or native_run.get('head_sha') != native.get('revision')
            or not re.fullmatch(r'[a-f0-9]{40}', str(native.get('revision')))
            or native_run.get('path') != workflow or native_run.get('head_branch') != 'main'
            or native_run.get('event') not in {'workflow_run', 'workflow_dispatch'}
            or native_run.get('repository', {}).get('full_name') != repository
            or native_run.get('head_repository', {}).get('full_name') != repository
            or native_run.get('status') not in {'in_progress', 'completed'}
            or native_run.get('conclusion') not in {None, 'success'}):
        raise ValueError('The native evidence does not belong to the canonical delivery workflow')
    # The canonical main workflow may contain a later accepted repair to the
    # delivery tools. Bind the code actually executing here to the active
    # canonical workflow run (either Deliver application release, or Promote
    # release channels for a staged Recommended promotion), while root remains
    # the separate immutable published application checkout above.
    executing_revision = native['revision']
    staged_promotion = record.get('promotion')
    if staged_promotion is not None:
        if not isinstance(staged_promotion, dict):
            raise ValueError('Staged promotion provenance is invalid')
        promo_id, promo_attempt = (checks.positive_id(staged_promotion.get(key)) for key in ('id', 'attempt'))
        promo_rev = staged_promotion.get('revision')
        promo_run = checks.gh('api', f'repos/{repository}/actions/runs/{promo_id}')
        if (native_run.get('status') != 'completed' or native_run.get('conclusion') != 'success'
                or promo_run.get('id') != promo_id or promo_run.get('run_attempt') != promo_attempt
                or promo_run.get('head_sha') != promo_rev
                or not re.fullmatch(r'[a-f0-9]{40}', str(promo_rev))
                or promo_run.get('path') != delivery_owner.STAGED_PROMOTION_WORKFLOW
                or promo_run.get('head_branch') != 'main'
                or promo_run.get('event') != 'workflow_dispatch'
                or promo_run.get('repository', {}).get('full_name') != repository
                or promo_run.get('head_repository', {}).get('full_name') != repository
                or promo_run.get('status') not in {'in_progress', 'completed'}
                or promo_run.get('conclusion') not in {None, 'success'}):
            raise ValueError('The staged promotion evidence does not belong to the canonical promotion workflow')
        executing_revision = promo_rev
    tooling_root = Path(__file__).resolve().parents[1]
    if run('git', 'rev-parse', 'HEAD', cwd=tooling_root) != executing_revision:
        raise ValueError('Executing delivery tools differ from the canonical main workflow source')
    jobs = checks.publisher_jobs(repository, native_run)
    pages = checks.gh('api', '--paginate', '--slurp',
                     f'repos/{repository}/actions/runs/{native_id}/artifacts?per_page=100')
    artifacts = [item for page in pages for item in page['artifacts']]

    inventories = {}
    def confirmed(artifact):
        artifact = composition.validate_artifact(artifact)
        selected_tag, name = artifact['url'][len(composition.RELEASE_URL):].split('/')
        if selected_tag not in inventories:
            inventories[selected_tag] = delivery_owner.inventory(selected_tag)
        item = inventories[selected_tag].get(name)
        if item is None or delivery_owner.asset(item) != artifact:
            raise ValueError('Public package differs from its original native delivery evidence')
        return artifact

    inventories[tag] = delivery_owner.inventory(tag)
    plan_asset = delivery_owner.asset(inventories[tag][delivery_owner.PLAN])
    plan_raw, plan = delivery_owner.read_plan(plan_asset, targets=targets)
    if (hashlib.sha256(plan_raw).hexdigest() != record.get('planSha256')
            or any(plan.get(key) != record.get(key) for key in ('version', 'revision', 'tag', 'sequence', 'publisher'))):
        raise ValueError('Delivery differs from its original frozen public plan')
    app_asset = delivery_owner.asset(inventories[tag][availability.APPLICATION])
    app_raw = delivery_owner.read_asset(app_asset)
    app = channels.decode(app_raw)
    wheel = availability.application(app, tag[1:], revision)
    facts = {}
    for key, artifact in plan['application'].items():
        artifact = confirmed(artifact)
        name = artifact['url'].rsplit('/', 1)[1]
        if key in {'wheel', 'sdist'} and app['assets'].get(name) != artifact['sha256']:
            raise ValueError('Application readiness differs from the original composition')
        facts[name] = artifact
    # An edge cache can still serve the catalog from before the promotion, even
    # after another read saw the new one. Other channels may have moved on.
    try:
        public_catalog = delivery_owner.public_readback(
            {target: record['targets'][target].get('artifact') for target in targets}, channel='recommended',
            read=channels.read_public)['catalog']
    except RuntimeError as error:
        raise ValueError('Recommended does not select this exact native-qualified recipe: the public catalog '
                         'stayed stale or different through the propagation wait. Resume; do not republish.') from error
    public_catalog_raw = delivery_owner.encoded(public_catalog)
    catalog_read = lambda url: public_catalog_raw if url == channels.CATALOG_URL else channels.read_public(url)
    readiness, original_evidence = [], {}
    for target in sorted(targets):
        candidates = [job for job in jobs if job.get('name') == f'deliver ({target})']
        if not candidates or any(job.get('run_id') != native_id or job.get('head_sha') != native['revision']
                or type(job.get('run_attempt')) is not int or not 0 < job['run_attempt'] <= native_attempt for job in candidates):
            raise ValueError('The native target has no exact original job identity')
        attempt = max(job['run_attempt'] for job in candidates)
        latest = [job for job in candidates if job['run_attempt'] == attempt]
        if len(latest) != 1 or latest[0].get('conclusion') != 'success':
            raise ValueError('The latest native target job did not pass')
        name = f'release-delivery-{native_id}-{target}-{attempt}'
        matches = [item for item in artifacts if item.get('name') == name]
        if (len(matches) != 1 or matches[0].get('workflow_run', {}).get('id') != native_id
                or matches[0]['workflow_run'].get('head_sha') != native['revision']):
            raise ValueError('The original native target artifact is missing or ambiguous')
        documents = composed_original_documents(repository, matches[0], Path(dist))
        values = {name: channels.decode(raw, limit=bundles.MAX_MANIFEST_BYTES) for name, raw in documents.items()}
        observed, chosen = values['target.json'], record['targets'][target]
        if (observed.get('kind') != 'hosted-application-target' or observed.get('status') != 'passed'
                or observed.get('phase') != 'complete' or observed.get('target') != target
                or observed.get('workflowRun') != native_id or observed.get('workflowAttempt') != attempt
                or chosen.get('workflowAttempt') != attempt
                or observed.get('toolRevision') != native['revision']
                or chosen.get('toolRevision') != native['revision']
                or any(observed.get(key) != record.get(key) for key in
                       ('version', 'revision', 'sequence', 'publisher', 'planSha256'))
                or any(observed.get(key) != chosen.get(field) for key, field in
                       (('recipe', 'artifact'), ('archive', 'archive'), ('smoke', 'smoke')))):
            raise ValueError('Caller delivery differs from the original native result')
        recipe = delivery_owner.bound_recipe(plan, target, values['recipe.json'])
        selected = channels.resolve('recommended', platform_target=target, read=catalog_read)
        if recipe != chosen['recipe'] or selected != {'channel': 'recommended', 'artifact': chosen['artifact'], 'recipe': recipe}:
            raise ValueError('Recommended does not select this exact native-qualified recipe')
        for artifact in [chosen['artifact'], chosen['archive'], *(recipe[key] for key in channels.FILES)]:
            confirmed(artifact)
        if (hashlib.sha256(documents['recipe.json']).hexdigest() != chosen['artifact']['sha256']
                or len(documents['recipe.json']) != chosen['artifact']['size']
                or hashlib.sha256(documents['manifest.json']).hexdigest() != recipe['manifest']['sha256']
                or len(documents['manifest.json']) != recipe['manifest']['size']):
            raise ValueError('Original composed metadata differs from the public selection')
        smoke, sealed = values['smoke.json'], values['archive.json']
        if (smoke != chosen['smoke'] or smoke.get('schemaVersion') != 1
                or smoke.get('scope') != 'public-composed-package' or smoke.get('status') != 'passed'
                or smoke.get('recipe') != chosen['artifact'] or smoke.get('recipeSha256') != chosen['artifact']['sha256']
                or any(smoke.get(key) != recipe[key] for key in ('version', 'revision', 'target', 'sequence'))
                or smoke.get('temporaryFilesRemoved') is not True
                or any(smoke.get('checks', {}).get(key) is not True for key in
                       ('publicBytes', 'completeInventory', 'nativeImports', 'workerImports', 'payloadUnchanged'))):
            raise ValueError('The original native package smoke did not qualify this recipe')
        stem = f'amplifier-unified-{tag[1:]}-{target}'
        if (any(sealed.get(key) != expected for key, expected in {
                'version': tag[1:], 'source': revision, 'revision': revision, 'target': target,
                'archive': stem + '.zip', 'manifest': stem + '.manifest.json',
                'sha256': chosen['archive']['sha256'], 'manifestSha256': recipe['manifest']['sha256']}.items())
                or chosen['archive']['url'] != composition.RELEASE_URL + tag + '/' + stem + '.zip'
                or recipe['manifest']['url'] != composition.RELEASE_URL + tag + '/' + stem + '.manifest.json'):
            raise ValueError('The complete archive is not the exact original sealed composition')
        publication = values['publication.json']
        if (publication.get('published') is not True or publication.get('tag') != tag
                or publication.get('source') != revision or publication.get('existingAssetsUnchanged') is not True
                or not {stem + '.zip', stem + '.manifest.json', composition.recipe_name(recipe)}
                    <= set(publication.get('assets', []))):
            raise ValueError('The original native job did not publish its complete composition')
        manifest = values['manifest.json']
        python = 'python/python.exe' if target.startswith('windows-') else 'python/bin/python3.13'
        inventory = composition._inventory(manifest.get('files'), target=target, reserved=('bundle.json',))
        expected_runtime_input = plan['targets'][target].get('runtimeInputSha256')
        if expected_runtime_input is None and 'nativeCandidate' in plan['targets'][target]:
            candidate_input = (manifest.get('composition') or {}).get('runtimeInputSha256')
            if composition._sha(candidate_input):
                expected_runtime_input = candidate_input
        if (any(manifest.get(key) != expected for key, expected in {'schema_version': 1,
                'product': 'amplifier-unified', 'version': tag[1:], 'source': revision,
                'target': target, 'python': python}.items()) or python not in inventory
                or not composition._sha(expected_runtime_input)
                or manifest.get('composition') != {'schemaVersion': 1, 'kind': 'amplifier-composed-payload',
                    'runtimeInputSha256': expected_runtime_input}):
            raise ValueError('The complete composition differs from its legacy-reader identity')
        host = {'target': target, 'archive': stem + '.zip', 'manifest': stem + '.manifest.json',
                'sha256': chosen['archive']['sha256'], 'manifestSha256': recipe['manifest']['sha256']}
        # Readiness selects immutable bytes, so a later successful observation
        # of those same bytes must not change it. Preserve exact Actions origins
        # in this invocation's evidence instead of restamping the public record.
        original_evidence[target] = {'runId': native_id, 'attempt': attempt, 'toolRevision': native['revision'],
            'artifactId': matches[0]['id'], 'artifactSha256': matches[0]['digest'][7:]}
        ready = {'schemaVersion': 1, 'kind': 'platform-release', 'version': tag[1:], 'source': revision,
                 'applicationWheelSha256': wheel, 'hosts': [host], 'composedDelivery': {
                     'publisher': publisher, 'recipe': chosen['artifact'], 'runtime': recipe['runtime'],
                     'scope': 'public-composed-package'}}
        availability.platform(ready, tag[1:], revision, target, wheel)
        readiness.append((availability.platform_name(tag[1:], target), ready))
        facts[stem + '.zip'], facts[stem + '.manifest.json'] = chosen['archive'], recipe['manifest']

    # Every source, original attempt, native result and public selection passed.
    # No package is uploaded here and no original producer claim is synthesized.
    dist = Path(dist)
    dist.mkdir(parents=True, exist_ok=True)
    application = platform.write_record(dist / availability.APPLICATION, app)
    paths = [application, *(platform.write_record(dist / name, value) for name, value in readiness),
             *(dist / name for name in facts)]
    removed = platform.advertise(root, repository, tag, revision, dist,
        owner=SimpleNamespace(run=run), paths=paths, published_facts=facts, append_readiness=True)
    return {'advertised': True, 'tag': tag, 'source': revision, 'packageAssetsUnchanged': True,
            'provenance': 'hosted-composition', 'targets': sorted(targets),
            'nativeEvidence': original_evidence,
            'supersededAdvertisementsRemoved': removed}


def publish(root, repository, tag, revision, dist, *, assets_only=False):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid release repository")
    if tag != "v" + version_at(root) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Release identity does not match validated checkout")
    if run("git", "rev-parse", "HEAD", cwd=root) != revision:
        raise ValueError("Release commit changed after validation")
    # New sources always separate package publication from old-reader discovery,
    # even if a caller invokes the historical command by habit.
    assets_only = assets_only or composition_source(root)
    verify_dist(root, dist, tag[1:], repository, revision)
    native = complete_host_assets(root, dist, tag[1:], revision)
    windows = consumer_assets(root, dist, tag[1:], revision)
    independent = False
    application = []
    if (root / 'scripts/platform_release.py').is_file():
        sys.path.insert(0, str(root / 'scripts'))
        from consumer_release_handoff import independent_platforms
        independent = independent_platforms(root)
        if independent:
            from platform_release import application_asset
            application = application_asset(root, dist, tag[1:], revision)
            from platform_release import require_bridge, advertisements, check_advertisements
            from types import SimpleNamespace
            publication_owner = SimpleNamespace(run=run)
            if not assets_only:
                bridge = require_bridge(root, repository, tag[1:], owner=publication_owner)
                ads = advertisements(dist, tag[1:], revision, bridge, [*application, *native])
                check_advertisements(repository, bridge, ads, owner=publication_owner)
        else:
            from platform_release import bridge_asset
            application = bridge_asset(root, dist, tag[1:], revision)
    # Recheck remote immediately before mutation. Tags are never moved or deleted.
    remote = run("git", "ls-remote", "origin", "refs/tags/" + tag, "refs/tags/" + tag + "^{}", cwd=root)
    rows = [line.split() for line in remote.splitlines()]
    resolved = next((row[0] for row in rows if row[1].endswith("^{}")), rows[0][0] if rows else None)
    if resolved is not None and resolved != revision:
        raise ValueError("Remote release tag points elsewhere; refusing to move an immutable tag")
    listing = ("gh", "release", "list", "--repo", repository, "--limit", "1000", "--json", "tagName,isDraft,isPrerelease")
    releases = None
    if not independent and not assets_only:
        # Only a publication that is not independent can take GitHub's latest
        # marker. It reads the releases before it creates the tag, so a refusal
        # leaves nothing behind.
        releases = json.loads(run(*listing))
        if not newer_published(releases, tag):
            require_latest_promotion(root, tag[1:])
    if resolved is None:
        if not run("git", "tag", "--list", tag, cwd=root):
            run("git", "tag", tag, revision, cwd=root)
        elif run("git", "rev-parse", tag + "^{commit}", cwd=root) != revision:
            raise ValueError("Local release tag points elsewhere")
        run("git", "push", "origin", "refs/tags/" + tag, cwd=root)
    if releases is None:
        releases = json.loads(run(*listing))
    release = next((item for item in releases if item["tagName"] == tag), None)
    if release and release.get("isPrerelease"):
        raise ValueError("Existing release is a prerelease; stable publication requires explicit review")
    if release and not release["isDraft"]:
        if independent and not assets_only:
            from platform_release import advertise
            advertise(root, repository, tag, revision, dist, owner=publication_owner, paths=[*application, *native])
        print("Release already published; immutable tag and assets left unchanged.")
        return
    notes = release_notes(root, tag[1:])
    notes_file = dist / 'RELEASE_NOTES.md'
    if notes:
        # Installer versions advance independently. The maintained download
        # guide names only available installers; neither this tag nor GitHub's
        # latest marker necessarily has the installer for the person's device.
        guides = f'https://github.com/{repository}/blob/main/docs'
        notes_file.write_text(
            '**[Download Amplifier](https://microsoft.github.io/amplifier/)** · '
            f'[Installation help]({guides}/INSTALL.md) · '
            f'[Help repairing Amplifier]({guides}/RESET.md)\n\n'
            'Already installed? Open **Settings → Updates & repair**.\n\n' + notes)
    if release is None:
        run("gh", "release", "create", tag, "--repo", repository, "--verify-tag", "--draft", "--title",
            "Amplifier " + tag[1:], *(['--notes-file', str(notes_file)] if notes else ['--generate-notes']))
    elif notes:
        run('gh', 'release', 'edit', tag, '--repo', repository, '--notes-file', str(notes_file))
    assets = [*sorted(dist.glob("*.whl")), *sorted(dist.glob("*.tar.gz")),
              *common_application(root, dist, tag[1:], revision), dist / "SHA256SUMS", *windows, *native, *application]
    run("gh", "release", "upload", tag, *map(str, assets), "--repo", repository, "--clobber")
    # Do not make an older repair release latest over an already published newer version.
    newer = newer_published(releases, tag)
    run("gh", "release", "edit", tag, "--repo", repository, "--draft=false", "--latest=" + str(not newer and not independent and not assets_only).lower())
    if independent and not assets_only:
        from platform_release import advertise
        advertise(root, repository, tag, revision, dist, owner=publication_owner, paths=[*application, *native])
    print("Published " + tag + " at " + revision)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'In an owned prepared isolated environment, start: '
        'prepare --version X.Y.Z --notes-file /path/to/entry.json --build. '
        'The entry is one JSON object with version, title, changes (a nonempty list), '
        'and optional notices and date (YYYY-MM-DD). A new entry defaults to its UTC preparation '
        'day; this cut date can differ from publication after midnight. Authored dates and retries '
        'are preserved. Then run uv sync --locked --dry-run --group dev --group artifacts. '
        'Coordinate one owner, version and publisher; reuse matching dependencies. '
        'Output names the remaining steps; merging the prepared PR starts existing publication '
        'and installed-package smoke workflows. Preparation never commits or publishes. '
        'See docs/validation/release-qualification.md for version choice and recovery.'
        ' For source-record candidates, stage-source and verify also require '
        '--version X.Y.Z --repository OWNER/REPO --revision FULL_COMMIT_SHA. '
        'The workflow verifies its candidate receipt before staging; the record is not publication proof.'
    ))
    parser.add_argument("command", choices=["prepare", "import-dates", "plan", "stage-source", "verify", "publish", "publish-assets", "advertise", "advertise-composed", "publish-platform", "publish-composition"])
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--version")
    parser.add_argument("--notes-file", type=Path, help="One authored release entry as JSON (prepare only)")
    parser.add_argument("--releases-file", type=Path, help="Saved GitHub releases API array; import-dates fills only missing dates from stable published_at UTC days")
    parser.add_argument("--expected-notes-sha256", help="Reviewed SHA-256 of release-notes.json before import-dates")
    parser.add_argument("--build", action="store_true", help="Run the canonical frontend build in the current prepared environment (prepare only)")
    parser.add_argument("--defer-runtime-refresh", action="store_true", help="Mark [tool.amplifier.release].runtime_refresh for this version so automatic delivery defers until fresh native runtimes are built (prepare only)")
    parser.add_argument("--tag")
    parser.add_argument("--revision", help="Full selected commit SHA (plan, stage-source, verify, publish)")
    parser.add_argument("--fetch-tag", action="store_true", help="Fetch only the exact remote version tag before planning")
    parser.add_argument("--repository", help="Selected GitHub owner/repo (stage-source, verify, publish)")
    parser.add_argument("--recipe-receipt", type=Path, help="Original package_consumer_composition release result (publish-composition)")
    parser.add_argument("--host-archive-receipt", type=Path,
        help="Exact package_consumer_archive seal result for the selected composition; append its complete ZIP (publish-composition)")
    runtime_proof = parser.add_mutually_exclusive_group()
    runtime_proof.add_argument("--native-original", type=Path, help="Original qualified native artifact directory for a new runtime")
    runtime_proof.add_argument("--runtime-origin-recipe", type=Path,
        help="Earlier public composition recipe beside its original app/runtime/manifest, for a metadata-only runtime re-split")
    parser.add_argument("--bootstrap-receipt", type=Path, help="Original package_consumer_bootstrap build result (publish-composition)")
    parser.add_argument("--installer-receipt", type=Path, action="append", default=[], help="Original online installer result; repeat per target (publish-composition)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--delivery", type=Path, help="All-target hosted delivery result (advertise-composed only)")
    args = parser.parse_args()
    root = Path.cwd()
    if args.command == "prepare":
        if not args.version or not args.notes_file:
            parser.error('prepare requires --version and --notes-file')
        try:
            result = prepare(root, args.version, args.notes_file, args.build,
                             defer_runtime_refresh=args.defer_runtime_refresh)
        except (ValueError, OSError) as exc:
            parser.exit(1, f'Release preparation failed: {exc}\n')
        print(json.dumps(result))
    elif args.command == "import-dates":
        if not args.releases_file or not args.expected_notes_sha256:
            parser.error('import-dates requires --releases-file and --expected-notes-sha256')
        try:
            result = import_dates(root, args.releases_file, args.expected_notes_sha256)
        except (ValueError, OSError) as exc:
            parser.exit(1, f'Release date import failed: {exc}\n')
        print(json.dumps(result))
    elif args.command == "plan":
        result = plan(root, args.revision, fetch_tag=args.fetch_tag)
        if args.output:
            with args.output.open("a") as output:
                output.write("".join(f"{key}={value}\n" for key, value in result.items()))
        print(json.dumps(result))
    elif args.command == 'stage-source':
        try:
            result = stage_source(root, args.repository, args.revision, args.version)
        except (ValueError, OSError) as exc:
            parser.exit(1, f'Source record staging failed: {exc}\n')
        print(json.dumps(result))
    elif args.command == "verify":
        try:
            verify_dist(root, args.dist, args.version, args.repository, args.revision)
        except (ValueError, OSError) as exc:
            parser.exit(1, f'Release verification failed: {exc}\n')
    elif args.command == 'publish-platform':
        from platform_release import publish as publish_platform
        print(json.dumps(publish_platform(root, args.repository, args.tag, args.revision, args.dist,
                                         owner=sys.modules[__name__])))
    elif args.command == 'publish-composition':
        from platform_release import publish_composition
        print(json.dumps(publish_composition(root, args.repository, args.tag, args.revision, args.dist,
            owner=sys.modules[__name__], recipe_receipt=args.recipe_receipt, native_original=args.native_original,
            runtime_origin_recipe=args.runtime_origin_recipe,
            host_archive_receipt=args.host_archive_receipt,
            bootstrap_receipt=args.bootstrap_receipt, installer_receipts=args.installer_receipt)))
    elif args.command == 'advertise':
        print(json.dumps(advertise(root, args.repository, args.tag, args.revision, args.dist)))
    elif args.command == 'advertise-composed':
        if args.delivery is None:
            parser.error('advertise-composed requires --delivery')
        print(json.dumps(advertise_composed(root, args.repository, args.tag, args.revision, args.dist, args.delivery)))
    else:
        publish(root, args.repository, args.tag, args.revision, args.dist,
                assets_only=args.command == 'publish-assets')


if __name__ == "__main__":
    main()
