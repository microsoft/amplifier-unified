"""Release identity and package checks, with only isolated local Git repositories."""
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest
import yaml

spec=importlib.util.spec_from_file_location('application_release',Path(__file__).parents[1]/'scripts/release.py')
release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)


def git(root,*args):
    return subprocess.check_output(['git',*args],cwd=root,text=True,stderr=subprocess.DEVNULL).strip()


@pytest.fixture
def repository(tmp_path):
    (tmp_path/'amplifier_web/static/assets').mkdir(parents=True)
    (tmp_path/'pyproject.toml').write_text('[project]\nname="amplifier-unified"\nversion="1.2.3"\n')
    (tmp_path/'amplifier_web/__init__.py').write_text('__version__ = "1.2.3"\n')
    (tmp_path/'amplifier_web/static/index.html').write_text('<script src="/assets/app.js"></script>')
    (tmp_path/'amplifier_web/static/assets/app.js').write_text('console.log("packaged")')
    (tmp_path/'amplifier_web/release_notes.py').write_text((Path(__file__).parents[1]/'amplifier_web/release_notes.py').read_text())
    (tmp_path/'amplifier_web/release-notes.json').write_text(json.dumps({'schemaVersion':1,'releases':[{'version':'1.2.3','title':'Fixture release','changes':['A useful change.'],'notices':[{'id':'migration','title':'Review settings','detail':'Settings moved.','action':'Review your defaults.'}]}]}))
    git(tmp_path,'init','-b','main');git(tmp_path,'config','user.email','release-test@example.invalid');git(tmp_path,'config','user.name','Fixture')
    git(tmp_path,'add','.');git(tmp_path,'commit','-m','release')
    return tmp_path


def distributions(root):
    dist=root/'dist';dist.mkdir(exist_ok=True)
    with zipfile.ZipFile(dist/'amplifier_unified-1.2.3-py3-none-any.whl','w') as wheel:
        wheel.writestr('amplifier_unified-1.2.3.dist-info/METADATA','Name: amplifier-unified\nVersion: 1.2.3\n')
        for path in (root/'amplifier_web').rglob('*'):
            if path.is_file():wheel.write(path,path.relative_to(root))
    with tarfile.open(dist/'amplifier_unified-1.2.3.tar.gz','w:gz') as source:
        for path in [root/'pyproject.toml', *(path for path in (root/'amplifier_web').rglob('*') if path.is_file())]:
            source.add(path,'amplifier_unified-1.2.3/'+str(path.relative_to(root)))
    return dist


def promote(root):
    """Record in the fixture source that its version may take GitHub's latest marker."""
    project=root/'pyproject.toml'
    project.write_text(project.read_text()+'[tool.amplifier.release]\nlatest_promotion = { "1.2.3" = "pre-floor-updaters-retired" }\n')


@pytest.fixture
def preparation(repository, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            assert tz is timezone.utc
            return cls(2026, 11, 17, 23, 59, tzinfo=tz)
    monkeypatch.setattr(release, 'datetime', Clock)
    (repository/'frontend').mkdir()
    (repository/'frontend/package.json').write_text('{}')  # Explicit historical bundled fixture.
    (repository/'uv.lock').write_text('''version = 1
revision = 3
[[package]]
name = "amplifier-unified"
version = "1.2.3" # root only
source = { editable = "." }
[[package]]
name = "other-dependency"
version = "1.2.3"
source = { registry = "https://pypi.org/simple" }
''')
    notes = repository/'authored-notes.json'
    notes.write_text(json.dumps({'version':'1.2.4','title':'Clearer release preparation',
                                'changes':['Prepare versions and authored notes together.']}))
    return repository, notes


def test_prepare_preserves_dirty_work_and_dependency_versions_without_git(preparation):
    root, notes = preparation
    project = root/'pyproject.toml'
    project.write_text(project.read_text() + 'description = "Uncommitted source change"\n')
    module = root/'amplifier_web/__init__.py'
    module.write_text(module.read_text() + 'CUSTOM = "Uncommitted source change"\n')
    history = json.loads((root/'amplifier_web/release-notes.json').read_text())
    history['releases'][0]['notices'][0]['previousTitles'] = ['Older editorial title']
    (root/'amplifier_web/release-notes.json').write_text(json.dumps(history))
    before = {name:(root/name).read_text() for name in ('pyproject.toml','amplifier_web/__init__.py','uv.lock')}
    shutil.rmtree(root/'.git')  # Queued source snapshots do not need Git metadata.
    result = release.prepare(root, '1.2.4', notes)
    assert result['buildStatus'] == 'not-run'
    assert len(result['changedFiles']) == 4
    for name in ('pyproject.toml','amplifier_web/__init__.py'):
        assert (root/name).read_text() == before[name].replace('1.2.3','1.2.4')
    assert (root/'uv.lock').read_text() == before['uv.lock'].replace('version = "1.2.3" # root only', 'version = "1.2.4" # root only')
    assert tomllib.loads((root/'uv.lock').read_text())['package'][1]['version'] == '1.2.3'
    updated = json.loads((root/'amplifier_web/release-notes.json').read_text())
    assert updated['releases'][1:] == history['releases']
    assert updated['releases'][0] == {**json.loads(notes.read_text()), 'date': '2026-11-17'}
    saved = {name:((root/name).read_bytes(), (root/name).stat().st_mtime_ns) for name in result['changedFiles']}
    assert release.prepare(root, '1.2.4', notes)['changedFiles'] == []
    assert saved == {name:((root/name).read_bytes(), (root/name).stat().st_mtime_ns) for name in saved}


@pytest.mark.parametrize('invalid', ['notes-version','empty-changes','existing-notes','future-history','invalid-date',
                                    'downgrade','stale-lock','duplicate-root','malformed-lock'])
def test_prepare_rejects_invalid_inputs_before_any_write(preparation, invalid):
    root, notes = preparation
    version = '1.2.4'
    entry = json.loads(notes.read_text())
    if invalid == 'notes-version':
        entry['version'] = '1.2.5'
    elif invalid == 'empty-changes':
        entry['changes'] = []
    elif invalid == 'invalid-date':
        entry['date'] = '2026-02-29'
    elif invalid in {'existing-notes','future-history'}:
        path = root/'amplifier_web/release-notes.json'
        history = json.loads(path.read_text())
        history['releases'].insert(0, {**entry, 'version':'1.2.4' if invalid == 'existing-notes' else '1.2.5',
                                      'title':'Previously authored different notes'})
        path.write_text(json.dumps(history))
    elif invalid == 'downgrade':
        version = entry['version'] = '1.2.2'
    else:
        path = root/'uv.lock'
        content = path.read_text()
        if invalid == 'stale-lock':
            content = content.replace('"1.2.3" # root only', '"1.2.2" # root only')
        elif invalid == 'duplicate-root':
            content += '\n[[package]]\nname="amplifier-unified"\nversion="1.2.3"\nsource={virtual="."}\n'
        else:
            content = 'invalid preamble\n' + content
        path.write_text(content)
    notes.write_text(json.dumps(entry))
    names = ('pyproject.toml','amplifier_web/__init__.py','uv.lock','amplifier_web/release-notes.json')
    before = {name:(root/name).read_bytes() for name in names}
    with pytest.raises(ValueError):
        release.prepare(root, version, notes)
    assert before == {name:(root/name).read_bytes() for name in names}


def test_prepare_keeps_date_on_retry_across_utc_midnight(preparation, monkeypatch):
    root, notes = preparation
    release.prepare(root, '1.2.4', notes)
    path = root / 'amplifier_web/release-notes.json'
    before = path.read_bytes(), path.stat().st_mtime_ns
    class Tomorrow(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2026, 11, 18, tzinfo=tz)
    monkeypatch.setattr(release, 'datetime', Tomorrow)
    assert release.prepare(root, '1.2.4', notes)['changedFiles'] == []
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert json.loads(path.read_text())['releases'][0]['date'] == '2026-11-17'


def test_prepare_respects_authored_date_and_rejects_conflicting_retry(preparation):
    root, notes = preparation
    authored = {**json.loads(notes.read_text()), 'date': '2026-11-16'}
    notes.write_text(json.dumps(authored))
    release.prepare(root, '1.2.4', notes)
    path = root / 'amplifier_web/release-notes.json'
    assert json.loads(path.read_text())['releases'][0] == authored
    assert release.prepare(root, '1.2.4', notes)['changedFiles'] == []
    before = path.read_bytes()
    notes.write_text(json.dumps({**authored, 'date': '2026-11-18'}))
    with pytest.raises(ValueError, match='Different notes'):
        release.prepare(root, '1.2.4', notes)
    assert path.read_bytes() == before


def test_prepare_identical_existing_undated_entry_is_still_a_noop(preparation):
    root, notes = preparation
    path = root / 'amplifier_web/release-notes.json'
    notes.write_text(json.dumps(json.loads(path.read_text())['releases'][0]))
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert release.prepare(root, '1.2.3', notes)['changedFiles'] == []
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def github_release(tag='v1.2.3', **changes):
    return {'tag_name': tag, 'draft': False, 'prerelease': False,
            'published_at': '2026-11-17T00:05:00Z', **changes}


def test_import_dates_only_fills_exact_published_stable_versions_and_preserves_everything(repository):
    root = repository
    path = root / 'amplifier_web/release-notes.json'
    history = json.loads(path.read_text())
    first = history['releases'][0]
    first['notices'][0]['previousTitles'] = ['Original title']
    first['extension'] = {'keep': ['exact']}
    history['releases'] += [{**first, 'version': f'1.2.{i}'} for i in range(2, -1, -1)]
    history['releases'][1]['date'] = '2026-11-16'  # Authored cut date, not publish time.
    path.write_text(json.dumps(history))
    source = root / 'github-releases.json'
    source.write_text(json.dumps([
        github_release(created_at='2026-11-16T01:00:00Z'),
        github_release('1.2.2'), github_release('v1.2.1', draft=True, published_at=None),
        github_release('v1.2.0', prerelease=True),
        github_release('v1.2.1-rc.1'), github_release('v01.2.1'),
        github_release('v11.2.1')]))
    before = path.read_bytes()
    digest = hashlib.sha256(before).hexdigest()
    result = release.import_dates(root, source, digest)
    expected = json.loads(before)
    expected['releases'][0]['date'] = '2026-11-17'
    assert json.loads(path.read_bytes()) == expected
    assert result['addedDates'] == 1 and result['addedVersions'] == ['1.2.3']
    assert result['undatedVersions'] == ['1.2.1', '1.2.0']
    assert result['releaseCount'] == 4
    assert result['beforeSha256'] == digest
    assert result['afterSha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert result['inputSha256'] == hashlib.sha256(source.read_bytes()).hexdigest()
    saved = path.read_bytes(), path.stat().st_mtime_ns
    assert release.import_dates(root, source, result['afterSha256'])['addedDates'] == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == saved
    with pytest.raises(ValueError, match='changed'):
        release.import_dates(root, source, digest)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


@pytest.mark.parametrize('rows', [None, {}, [], [None],
    [github_release(draft=0)], [github_release(prerelease=None)],
    [github_release(tag_name=None)], [github_release(published_at=None)],
    [github_release(published_at='2026-02-29T00:00:00Z')],
    [github_release(published_at='2026-11-17T00:00:00+01:00')],
    [github_release(), github_release('1.2.3')],
    [github_release(), github_release('v9.9.9', published_at='invalid')]])
def test_import_dates_validates_all_inputs_before_writing(repository, rows):
    path = repository / 'amplifier_web/release-notes.json'
    source = repository / 'github-releases.json'
    source.write_text(json.dumps(rows))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        release.import_dates(repository, source, hashlib.sha256(before).hexdigest())
    assert path.read_bytes() == before


def test_import_dates_fails_capacity_without_retiring_any_records(repository):
    path = repository / 'amplifier_web/release-notes.json'
    validator = release.notes_module(repository)
    compact = validator.serialize(json.loads(path.read_text())['releases'])
    path.write_text(compact)
    module = repository / 'amplifier_web/release_notes.py'
    module.write_text(module.read_text().replace('MAX_BYTES = 512_000',
        f'MAX_BYTES = {len(compact.encode("utf-8"))}'))
    source = repository / 'github-releases.json'
    source.write_text(json.dumps([github_release()]))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='too large'):
        release.import_dates(repository, source, hashlib.sha256(before).hexdigest())
    assert path.read_bytes() == before


def test_import_dates_never_applies_ordinary_history_retention(repository):
    path = repository / 'amplifier_web/release-notes.json'
    history = json.loads(path.read_text())
    history['releases'] += [{'version': f'0.1.{i}', 'title': 'Older release',
                            'changes': ['Fix'], 'notices': []} for i in range(300)]
    path.write_text(json.dumps(history))
    source = repository / 'github-releases.json'
    source.write_text(json.dumps([github_release()]))
    before = path.read_bytes()
    result = release.import_dates(repository, source, hashlib.sha256(before).hexdigest())
    assert result['releaseCount'] == 301
    assert json.loads(path.read_text())['releases'][1:] == history['releases'][1:]


def test_import_dates_refuses_concurrent_source_change(repository, monkeypatch):
    path = repository / 'amplifier_web/release-notes.json'
    source = repository / 'github-releases.json'
    source.write_text(json.dumps([github_release()]))
    before = path.read_bytes()
    concurrent = before + b'\n'
    validator = release.notes_module(repository)
    parse = validator.parse
    calls = []
    def validate(raw, expected=None):
        result = parse(raw, expected)
        calls.append(raw)
        if len(calls) == 2:
            path.write_bytes(concurrent)
        return result
    monkeypatch.setattr(validator, 'parse', validate)
    monkeypatch.setattr(release, 'notes_module', lambda root: validator)
    with pytest.raises(ValueError, match='changed during import'):
        release.import_dates(repository, source, hashlib.sha256(before).hexdigest())
    assert path.read_bytes() == concurrent


def test_import_dates_cli_requires_reviewed_source_hash(repository):
    script = Path(__file__).parents[1] / 'scripts/release.py'
    source = repository / 'github-releases.json'
    source.write_text(json.dumps([github_release()]))
    command = [sys.executable, str(script), 'import-dates', '--releases-file', str(source)]
    before = (repository / 'amplifier_web/release-notes.json').read_bytes()
    missing = subprocess.run(command, cwd=repository, capture_output=True, text=True)
    assert missing.returncode == 2 and 'requires' in missing.stderr
    result = subprocess.run([*command, '--expected-notes-sha256', hashlib.sha256(before).hexdigest()],
                            cwd=repository, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)['addedDates'] == 1


@pytest.mark.parametrize('outcome', ['passed','failed','stale-version'])
def test_prepare_optional_build_runs_only_the_existing_build_once(preparation, monkeypatch, outcome):
    root, notes = preparation
    calls = []
    def build(command, cwd):
        calls.append((command, cwd))
        (root/'amplifier_web/static/build.json').write_text(json.dumps({
            'version':'1.2.3' if outcome == 'stale-version' else '1.2.4','id':'fixture-build'}))
        return subprocess.CompletedProcess(command, 9 if outcome == 'failed' else 0)
    monkeypatch.setattr(release.subprocess, 'run', build)
    if outcome == 'passed':
        result = release.prepare(root, '1.2.4', notes, build=True)
        assert result['buildStatus'] == 'passed'
        assert result['build']['version'] == '1.2.4'
        assert result['nextSteps'][0].startswith('Run uv sync --locked --dry-run')
        assert not any('Run buildCommand' in step for step in result['nextSteps'])
    else:
        with pytest.raises(ValueError, match='prepared metadata retained' if outcome == 'failed' else 'does not match'):
            release.prepare(root, '1.2.4', notes, build=True)
        assert release.prepare(root, '1.2.4', notes)['changedFiles'] == []
    assert calls == [(['npm','run','build','--prefix','frontend'], root)]
    assert release.version_at(root) == '1.2.4'


def test_prepare_prunes_shared_history_before_bounds_and_is_idempotent(preparation):
    root, notes = preparation
    path = root / 'amplifier_web/release-notes.json'
    protected = json.loads(path.read_text())['releases'][0]
    protected['notices'][0]['previousTitles'] = ['Original title']
    protected['extension'] = {'untouched': True}
    ordinary = [{'version': f'0.1.{i}', 'title': 'Ordinary', 'changes': ['Fix'], 'notices': []}
                for i in range(511)]
    path.write_text(json.dumps({'schemaVersion': 1, 'releases': [protected, *ordinary]}))
    release.prepare(root, '1.2.4', notes)
    result = json.loads(path.read_text())['releases']
    assert result == [{**json.loads(notes.read_text()), 'date': '2026-11-17'}, protected, *reversed(ordinary[256:])]
    assert len(result) == 257  # One new + 255 older ordinary entries, plus the notice.
    before = {p: ((root/p).read_bytes(), (root/p).stat().st_mtime_ns) for p in
              ('pyproject.toml', 'amplifier_web/__init__.py', 'uv.lock', 'amplifier_web/release-notes.json')}
    assert release.prepare(root, '1.2.4', notes)['changedFiles'] == []
    assert before == {p: ((root/p).read_bytes(), (root/p).stat().st_mtime_ns) for p in before}


@pytest.mark.parametrize('pressure', ['count', 'bytes'])
def test_prepare_unfit_new_entry_fails_before_writing_any_metadata(preparation, pressure):
    root, notes = preparation
    module = root / 'amplifier_web/release_notes.py'
    if pressure == 'count':
        module.write_text(module.read_text().replace('MAX_RELEASES = 512', 'MAX_RELEASES = 1'))
    else:
        module.write_text(module.read_text().replace('MAX_BYTES = 512_000', 'MAX_BYTES = 500'))
        authored = json.loads(notes.read_text())
        authored['changes'] = ['é' * 200]
        notes.write_text(json.dumps(authored))
    names = ('pyproject.toml', 'amplifier_web/__init__.py', 'uv.lock', 'amplifier_web/release-notes.json')
    before = {name: (root/name).read_bytes() for name in names}
    with pytest.raises(ValueError, match='current release'):
        release.prepare(root, '1.2.4', notes)
    assert before == {name: (root/name).read_bytes() for name in names}


@pytest.mark.parametrize('valid_component', [True, False])
def test_prepare_verifies_selected_client_instead_of_matching_host_version(
        preparation, monkeypatch, valid_component):
    root, notes = preparation
    (root / 'components').mkdir()
    (root / 'components/web-client.source.json').write_text(json.dumps({
        'kind': 'amplifier-web-client-source', 'delivery': {'type': 'repository'}}))
    (root / 'tests/web').mkdir(parents=True)
    (root / 'tests/web/package.json').write_text('{}')
    (root / 'scripts').mkdir()
    (root / 'scripts/web_client_build.py').write_text('# Selected client builder fixture')
    calls = []

    def build(command, cwd):
        assert command == [sys.executable, 'scripts/web_client_build.py', 'build']
        assert cwd == root
        (root / 'amplifier_web/static/build.json').write_text(
            '{"version":"0.2.0","id":"independent-client"}')
        return subprocess.CompletedProcess(command, 0)

    def verify(selected):
        calls.append(selected)
        if not valid_component:
            raise ValueError('Installed client assets or provenance differ')

    import types
    monkeypatch.setitem(sys.modules, 'web_client_build', types.SimpleNamespace(verify=verify))
    monkeypatch.setattr(release.subprocess, 'run', build)
    if valid_component:
        result = release.prepare(root, '1.2.4', notes, build=True)
        assert result['version'] == '1.2.4'
        assert result['build']['version'] == '0.2.0'
    else:
        with pytest.raises(ValueError, match='assets or provenance differ'):
            release.prepare(root, '1.2.4', notes, build=True)
    assert calls == [root]


def test_prepare_cli_produces_metadata_without_installing_or_building(preparation):
    root, notes = preparation
    command = [sys.executable, str(Path(__file__).parents[1]/'scripts/release.py'), 'prepare']
    missing = subprocess.run(command, cwd=root, capture_output=True, text=True)
    assert missing.returncode == 2
    assert 'prepare requires --version and --notes-file' in missing.stderr
    result = subprocess.run([*command, '--version','1.2.4','--notes-file',str(notes)],
                            cwd=root, capture_output=True, text=True, check=True)
    payload = json.loads(result.stdout)
    assert payload['version'] == '1.2.4'
    assert payload['buildStatus'] == 'not-run'
    assert payload['buildCommand'] == ['npm','run','build','--prefix','frontend']
    assert payload['nextSteps'][0].startswith('Run buildCommand once')
    assert payload['nextSteps'][1].startswith('Run uv sync --locked --dry-run')
    assert 'change PR where practical; push early' in payload['nextSteps'][2]
    assert 'While required CI runs' in payload['nextSteps'][3]
    assert 'Reuse independent feature review' in payload['nextSteps'][3]
    assert 'exact reviewed head through repository protections' in payload['nextSteps'][3]
    assert 'Live adoption is separate' in payload['nextSteps'][-1]
    assert payload['guidance'].endswith('#preparing-a-version-change')


def test_prepare_help_describes_the_routine_single_build_path():
    script = Path(__file__).parents[1]/'scripts/release.py'
    help_text = ' '.join(subprocess.check_output([sys.executable, str(script), '--help'], text=True).split())
    assert 'prepare --version X.Y.Z --notes-file /path/to/entry.json --build' in help_text
    assert 'uv sync --locked --dry-run --group dev --group artifacts' in help_text
    assert 'Coordinate one owner, version and publisher' in help_text
    assert 'reuse matching dependencies' in help_text
    assert 'Preparation never commits or publishes' in help_text


def test_prepare_cli_reports_invalid_notes_without_traceback_or_source_changes(preparation):
    root, notes = preparation
    before = {path: path.read_bytes() for path in [root/'pyproject.toml', root/'uv.lock',
              root/'amplifier_web/__init__.py', root/'amplifier_web/release-notes.json']}
    notes.write_text('{"version":')
    result = subprocess.run([sys.executable, str(Path(__file__).parents[1]/'scripts/release.py'),
                             'prepare', '--version', '1.2.4', '--notes-file', str(notes)],
                            cwd=root, capture_output=True, text=True)
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.startswith('Release preparation failed: ')
    assert 'Traceback' not in result.stderr
    assert before == {path: path.read_bytes() for path in before}


def test_automatic_publication_only_watches_the_dedicated_version_owner():
    workflow = yaml.load((Path(__file__).parents[1]/'.github/workflows/release.yml').read_text(),
                         Loader=yaml.BaseLoader)
    assert workflow['on']['push'] == {'branches':['main'], 'paths':['amplifier_web/__init__.py']}
    assert 'release_revision' in workflow['on']['workflow_dispatch']['inputs']
    resolution = next(step for step in workflow['jobs']['prepare']['steps'] if step.get('id') == 'release')
    assert resolution['env']['SELECTED_RELEASE_REVISION'] == '${{ inputs.release_revision }}'
    assert 'plan --revision "$SELECTED_RELEASE_REVISION"' in resolution['run']


@pytest.mark.skipif(sys.platform == 'win32', reason='Detached publisher runs on Ubuntu')
@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('review_marker', [False, True])
def test_detached_workflow_plan_keeps_trusted_review_policy(repository, tmp_path_factory,
                                                           explicit, review_marker):
    """Exercise the real workflow copy and CLI outside the source checkout."""
    source = Path(__file__).parents[1]
    workflow = yaml.load((source/'.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    step = next(row for row in workflow['jobs']['prepare']['steps'] if row.get('id') == 'release')
    staging = '\n'.join(line for line in step['run'].splitlines() if line.startswith(('mkdir ', 'cp ')))
    command = next(line for line in step['run'].splitlines() if ' plan --revision ' in line)
    external = tmp_path_factory.mktemp('detached-publisher')
    runner, remote, output = external/'runner temp', external/'origin.git', external/'github-output'
    if review_marker:
        (repository/'amplifier_web/review-source.json').write_text('{}')
    # Poisoned target-side helpers prove imports come from the staged workflow,
    # including when a selected historical source lacks its own policy helper.
    (repository/'public_client_guard.py').write_text("raise AssertionError('wrong guard owner')\n")
    (repository/'amplifier_web/review_mode.py').write_text("raise AssertionError('wrong policy owner')\n")
    git(repository, 'add', '.'); git(repository, 'commit', '-m', 'detached target')
    revision = git(repository, 'rev-parse', 'HEAD')
    git(repository, 'clone', '--bare', str(repository), str(remote))
    git(repository, 'remote', 'add', 'origin', remote.as_uri())
    environment = {**os.environ, 'RUNNER_TEMP': str(runner), 'GITHUB_OUTPUT': str(output),
                   'SELECTED_RELEASE_REVISION': revision if explicit else '',
                   'GIT_ALLOW_PROTOCOL': 'file', 'PYTHONDONTWRITEBYTECODE': '1',
                   'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH']}
    environment.pop('PYTHONPATH', None)
    subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', staging], cwd=source,
                   env=environment, check=True, capture_output=True, timeout=15)
    assert (runner/'release-tools/amplifier_web/review_mode.py').read_bytes() == (
        source/'amplifier_web/review_mode.py').read_bytes()
    assert not (runner/'release-tools/amplifier_web/__init__.py').exists()
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', command], cwd=repository,
                            env=environment, capture_output=True, text=True, timeout=15)
    if review_marker:
        assert result.returncode != 0
        assert 'Unpublished review source cannot enter the public release workflow' in result.stderr
        assert not output.exists() and not result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {'version': '1.2.3', 'tag': 'v1.2.3',
                                             'revision': revision, 'existing_tag': False}
        assert f'revision={revision}\n' in output.read_text()
    assert git(repository, 'status', '--porcelain') == ''
    assert not (repository/'amplifier_web/release-source.json').exists()


@pytest.mark.parametrize('annotated',[False,True])
def test_release_plan_resumes_only_the_selected_commit(repository,annotated):
    original=git(repository,'rev-parse','HEAD')
    assert release.plan(repository)=={'version':'1.2.3','tag':'v1.2.3','revision':original,'existing_tag':False}
    git(repository,'tag',*(['-a','-m','release'] if annotated else []),'v1.2.3')
    assert release.plan(repository)['revision']==original
    (repository/'README.md').write_text('A fix that still needs a version bump')
    git(repository,'add','.');git(repository,'commit','-m','later')
    with pytest.raises(ValueError,match='selected commit'):
        release.plan(repository)
    assert git(repository,'rev-parse','v1.2.3^{commit}')==original
    git(repository,'checkout','--detach',original)
    assert release.plan(repository)['revision']==original
    (repository/'amplifier_web/__init__.py').write_text('__version__ = "1.2.4"\n')
    with pytest.raises(ValueError,match='matching stable versions'):release.plan(repository)


def test_release_refuses_a_tag_on_a_different_package_version(repository):
    git(repository,'tag','v1.2.4')
    (repository/'pyproject.toml').write_text('[project]\nversion="1.2.4"\n')
    (repository/'amplifier_web/__init__.py').write_text('__version__="1.2.4"\n')
    with pytest.raises(ValueError,match='immutable release tag'):release.plan(repository)


@pytest.mark.parametrize('annotated', [False, True])
@pytest.mark.parametrize('position', ['absent', 'same', 'older'])
def test_shallow_publication_fetches_only_exact_tag_and_preserves_identity(repository, annotated, position):
    original = git(repository, 'rev-parse', 'HEAD')
    git(repository, 'tag', 'unrelated-old-tag')
    (repository/'README.md').write_text('A later commit')
    git(repository, 'add', '.');git(repository, 'commit', '-m', 'later')
    current = git(repository, 'rev-parse', 'HEAD')
    git(repository, 'tag', 'unrelated-current-tag')
    if position != 'absent':
        git(repository, 'tag', *(['-a', '-m', 'release'] if annotated else []),
            'v1.2.3', original if position == 'older' else current)
    clone = repository.parent/(repository.name+'-shallow')
    subprocess.check_call(['git', 'clone', '-q', '--depth=1', '--no-tags', repository.as_uri(), str(clone)])
    assert git(clone, 'rev-parse', '--is-shallow-repository') == 'true'
    assert git(clone, 'tag', '--list') == ''
    if position == 'older':
        with pytest.raises(ValueError, match='selected commit'):
            release.plan(clone, fetch_tag=True)
    else:
        assert release.plan(clone, fetch_tag=True) == {
            'version':'1.2.3', 'tag':'v1.2.3', 'revision':current, 'existing_tag':position == 'same'}
    assert git(clone, 'tag', '--list').splitlines() == ([] if position == 'absent' else ['v1.2.3'])
    assert git(clone, 'rev-parse', 'HEAD') == current


def test_remote_tag_lookup_failure_is_not_treated_as_a_new_release(repository):
    git(repository, 'remote', 'add', 'origin', (repository/'unavailable.git').as_uri())
    with pytest.raises(ValueError, match='Release command failed: git ls-remote'):
        release.plan(repository, fetch_tag=True)


def test_manual_plan_can_qualify_merged_maintenance_commit_after_main_advances(repository):
    original = git(repository, 'rev-parse', 'HEAD')
    (repository/'pyproject.toml').write_text('[project]\nversion="2.0.0"\n')
    (repository/'amplifier_web/__init__.py').write_text('__version__="2.0.0"\n')
    git(repository, 'add', '.');git(repository, 'commit', '-m', 'next release')
    head = git(repository, 'rev-parse', 'HEAD')
    assert release.plan(repository, original) == {
        'version': '1.2.3', 'tag': 'v1.2.3', 'revision': original, 'existing_tag': False}
    assert git(repository, 'rev-parse', 'HEAD') == head
    assert release.plan(repository)['version'] == '2.0.0'
    git(repository, 'tag', 'v1.2.3', original)
    assert release.plan(repository, original)['existing_tag'] is True
    git(repository, 'tag', '-f', 'v1.2.3', head)
    with pytest.raises(ValueError, match='immutable release tag'):
        release.plan(repository, original)


@pytest.mark.parametrize('revision', ['main', 'abc123', '--all', 'f'*40])
def test_manual_plan_rejects_moving_invalid_and_unknown_references(repository, revision):
    with pytest.raises(ValueError):
        release.plan(repository, revision)


def test_manual_plan_rejects_unmerged_commit(repository):
    original = git(repository, 'rev-parse', 'HEAD')
    git(repository, 'checkout', '-b', 'unmerged')
    (repository/'unmerged.txt').write_text('not accepted')
    git(repository, 'add', '.');git(repository, 'commit', '-m', 'unmerged')
    other = git(repository, 'rev-parse', 'HEAD')
    git(repository, 'checkout', 'main')
    with pytest.raises(ValueError, match='ancestor'):
        release.plan(repository, other)
    assert git(repository, 'rev-parse', 'HEAD') == original


def test_manual_plan_rejects_tag_and_tree_object_shas(repository):
    git(repository, 'tag', '-a', '-m', 'annotated', 'candidate')
    for ref in ('candidate', 'HEAD^{tree}'):
        with pytest.raises(ValueError, match='ancestor'):
            release.plan(repository, git(repository, 'rev-parse', ref))


def test_frontend_verification_reads_each_member_once_in_archive_order(repository):
    prefix = 'amplifier_web/static/'
    names = [prefix + 'assets/app.js', prefix + 'index.html']
    reads = []

    def read(name):
        reads.append(name)
        return (repository / name).read_bytes()

    release.verify_frontend(repository, names, read, 'Source archive')
    assert reads == names


def test_release_distribution_verification_checks_source_assets_and_references(repository):
    dist=distributions(repository)
    release.verify_dist(repository,dist,'1.2.3')
    assert len((dist/'SHA256SUMS').read_text().splitlines())==2
    (repository/'amplifier_web/static/assets/app.js').write_text('different')
    with pytest.raises(ValueError,match='validated frontend bytes'):release.verify_dist(repository,dist,'1.2.3')
    (repository/'amplifier_web/static/index.html').write_text('<script src="/assets/missing.js"></script>')
    distributions(repository)
    with pytest.raises(ValueError,match='missing asset'):release.verify_dist(repository,dist,'1.2.3')


@pytest.mark.parametrize('missing', [None, 'status_protocol/publisher.py', 'other/tests/helper.py'])
def test_release_requires_selected_status_runtime_but_not_component_author_tests(repository, missing):
    standalone = 'components/status/tests/test_standalone.py'
    for name in [standalone, 'amplifier_web/status_protocol/publisher.py', 'amplifier_web/other/tests/helper.py']:
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('VALUE = "reviewed source"\n')
    dist = distributions(repository)
    wheel = next(dist.glob('*.whl'))
    omitted = set()
    if missing:
        omitted.add('amplifier_web/' + missing)
    with zipfile.ZipFile(wheel) as archive:
        entries = {name: archive.read(name) for name in archive.namelist() if name not in omitted}
    with zipfile.ZipFile(wheel, 'w') as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    # The app source archive retains author inputs; its wheel owns only selected runtime.
    source = next(dist.glob('*.tar.gz'))
    with tarfile.open(source) as archive:
        members = [(item, archive.extractfile(item).read()) for item in archive.getmembers()]
    with tarfile.open(source, 'w:gz') as archive:
        for item, raw in members:
            archive.addfile(item, io.BytesIO(raw))
        archive.add(repository / standalone, 'amplifier_unified-1.2.3/' + standalone)
    with tarfile.open(source) as archive:
        assert archive.extractfile('amplifier_unified-1.2.3/' + standalone).read() == (repository / standalone).read_bytes()
    if missing:
        with pytest.raises(ValueError, match='validated source/assets: amplifier_web/' + missing):
            release.verify_dist(repository, dist, '1.2.3')
        assert not (dist / 'SHA256SUMS').exists()
    else:
        release.verify_dist(repository, dist, '1.2.3')
        assert len((dist / 'SHA256SUMS').read_text().splitlines()) == 2


@pytest.mark.parametrize('kind', ['wheel', 'source'])
@pytest.mark.parametrize('change', ['missing', 'changed', 'extra'])
@pytest.mark.parametrize('asset', ['build.json', 'vendor/pdfjs/font.bin', 'licenses/vendor.txt'])
def test_release_requires_complete_frontend_bytes_in_both_formats(repository, kind, change, asset):
    """Files not directly referenced by index.html still belong to the release."""
    relative = 'amplifier_web/static/' + asset
    path = repository / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'validated content')
    dist = distributions(repository)
    if kind == 'wheel':
        target = next(dist.glob('*.whl'))
        with zipfile.ZipFile(target) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        name = relative
    else:
        target = next(dist.glob('*.tar.gz'))
        with tarfile.open(target) as archive:
            entries = {entry.name: archive.extractfile(entry).read() for entry in archive.getmembers()}
        name = 'amplifier_unified-1.2.3/' + relative
    if change == 'missing':
        del entries[name]
    elif change == 'changed':
        entries[name] = b'wrong content'
    else:
        entries[name + '.obsolete'] = b'old output'
    if kind == 'wheel':
        with zipfile.ZipFile(target, 'w') as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
    else:
        with tarfile.open(target, 'w:gz') as archive:
            for name, data in entries.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
    with pytest.raises(ValueError, match='frontend'):
        release.verify_dist(repository, dist, '1.2.3')
    assert not (dist / 'SHA256SUMS').exists()


@pytest.fixture
def source_candidate(repository):
    with (repository / 'pyproject.toml').open('a') as stream:
        stream.write('\n[tool.hatch.build]\nartifacts = ["/amplifier_web/release-source.json"]\n')
    (repository / '.gitignore').write_text('/dist/\n/amplifier_web/release-source.json\n__pycache__/\n*.pyc\n')
    git(repository, 'add', '.'); git(repository, 'commit', '-m', 'source record packaging')
    return repository, 'example/app', git(repository, 'rev-parse', 'HEAD'), '1.2.3'


def test_source_record_uses_exact_selected_source_without_publication_claim(source_candidate):
    root, repository, revision, version = source_candidate
    assert release.stage_source(*source_candidate)['staged'] is True
    path = root / 'amplifier_web/release-source.json'
    data = path.read_bytes()
    assert json.loads(data) == {'schema': 1, 'repository': repository, 'revision': revision, 'version': version}
    assert git(root, 'status', '--porcelain') == ''
    assert git(root, 'check-ignore', str(path))
    assert release.stage_source(*source_candidate)['staged'] is True
    assert path.read_bytes() == data
    dist = distributions(root)
    path.unlink()  # The separate publisher derives expectations; it need not retain staged metadata.
    release.verify_dist(root, dist, version, repository, revision)


@pytest.mark.parametrize('change', ['tracked', 'staged', 'untracked', 'removed-opt-in'])
def test_source_record_rejects_dirty_candidate_before_write(source_candidate, change):
    root, *_ = source_candidate
    if change == 'untracked':
        (root / 'new-input.py').write_text('changed')
    elif change == 'removed-opt-in':
        (root / 'pyproject.toml').write_text('[project]\nname="amplifier-unified"\nversion="1.2.3"\n')
    else:
        (root / 'amplifier_web/static/assets/app.js').write_text('changed')
        if change == 'staged':
            git(root, 'add', '.')
    with pytest.raises(ValueError):
        release.stage_source(*source_candidate)
    assert not (root / 'amplifier_web/release-source.json').exists()


@pytest.mark.parametrize('index,value', [(1, None), (1, 'https://github.com/example/app'), (2, None), (2, 'main'), (2, 'b' * 40), (3, '1.2.4')])
def test_source_record_rejects_wrong_selected_identity(source_candidate, index, value):
    args = list(source_candidate); args[index] = value
    with pytest.raises(ValueError):
        release.stage_source(*args)
    assert not (source_candidate[0] / 'amplifier_web/release-source.json').exists()


@pytest.mark.parametrize('operation', ['stage', 'verify'])
def test_source_record_old_ancestor_cannot_select_legacy_contract_for_new_head(source_candidate, operation):
    root, repository, _, version = source_candidate
    old_revision = git(root, 'rev-parse', 'HEAD^')
    with pytest.raises(ValueError, match='selected checkout'):
        if operation == 'stage':
            release.stage_source(root, repository, old_revision, version)
        else:
            release.verify_dist(root, distributions(root), version, repository, old_revision)
    assert not (root / 'amplifier_web/release-source.json').exists()


@pytest.mark.parametrize('kind', ['wheel', 'source'])
@pytest.mark.parametrize('change', ['missing', 'malformed', 'schema', 'repository', 'revision', 'version', 'extra-field', 'different-bytes', 'duplicate'])
def test_source_record_rejects_missing_or_changed_archive_facts(source_candidate, kind, change):
    root, repository, revision, version = source_candidate
    release.stage_source(*source_candidate)
    dist = distributions(root)
    relative = 'amplifier_web/release-source.json'
    target = next(dist.glob('*.whl' if kind == 'wheel' else '*.tar.gz'))
    if kind == 'wheel':
        with zipfile.ZipFile(target) as archive:
            entries = [(name, archive.read(name)) for name in archive.namelist()]
        name = relative
    else:
        with tarfile.open(target) as archive:
            entries = [(entry.name, archive.extractfile(entry).read()) for entry in archive.getmembers()]
        name = 'amplifier_unified-1.2.3/' + relative
    data = dict(entries)[name]
    if change == 'duplicate':
        entries.append((name, data))
    else:
        entries = [(entry, value) for entry, value in entries if entry != name]
        if change == 'malformed':
            data = b'{'
        elif change == 'different-bytes':
            data = json.dumps(json.loads(data), indent=2).encode()
        elif change != 'missing':
            value = json.loads(data); value[change] = 'changed'; data = json.dumps(value).encode()
        if change != 'missing': entries.append((name, data))
    if kind == 'wheel':
        with zipfile.ZipFile(target, 'w') as archive:
            for name, data in entries: archive.writestr(name, data)
    else:
        with tarfile.open(target, 'w:gz') as archive:
            for name, data in entries:
                entry = tarfile.TarInfo(name); entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
    with pytest.raises(ValueError, match='source record'):
        release.verify_dist(root, dist, version, repository, revision)
    assert not (dist / 'SHA256SUMS').exists()


def test_source_record_old_candidate_replay_remains_unstamped(repository):
    result = release.stage_source(repository, 'example/app', git(repository, 'rev-parse', 'HEAD'), '1.2.3')
    assert result['staged'] is False
    assert not (repository / 'amplifier_web/release-source.json').exists()
    release.verify_dist(repository, distributions(repository), '1.2.3')


def test_source_record_cli_explains_missing_identity(source_candidate):
    script = Path(__file__).parents[1] / 'scripts/release.py'
    result = subprocess.run([sys.executable, str(script), 'stage-source'], cwd=source_candidate[0], capture_output=True, text=True)
    assert result.returncode != 0 and 'repository' in result.stderr and 'Traceback' not in result.stderr
    help_text = subprocess.check_output([sys.executable, str(script), '--help'], text=True)
    assert '--repository OWNER/REPO' in help_text and '--revision FULL_COMMIT_SHA' in help_text


def test_unstamped_editable_metadata_needs_no_release_or_frontend_setup(tmp_path):
    pytest.importorskip('hatchling.build')
    source = tmp_path / 'source'; source.mkdir()
    root = Path(__file__).parents[1]
    shutil.copyfile(root / 'pyproject.toml', source / 'pyproject.toml')
    (source / 'README.md').write_text('Editable metadata fixture')
    (source / 'amplifier_web').mkdir()
    shutil.copyfile(root / 'amplifier_web/__init__.py', source / 'amplifier_web/__init__.py')
    metadata = tmp_path / 'metadata'; metadata.mkdir()
    code = '''import os, sys
from hatchling.build import prepare_metadata_for_build_editable
os.environ['PATH'] = ''
def deny(event, args):
    if event.startswith('socket.') or event in {'subprocess.Popen', 'os.system', 'os.posix_spawn'}:
        raise RuntimeError('Editable metadata attempted external work: ' + event)
sys.addaudithook(deny)
print(prepare_metadata_for_build_editable(sys.argv[1]))
'''
    result = subprocess.check_output([sys.executable, '-I', '-c', code, str(metadata)], cwd=source, text=True)
    assert (metadata / result.strip() / 'METADATA').is_file()
    from email.parser import Parser
    from packaging.requirements import Requirement
    values = Parser().parsestr((metadata / result.strip() / 'METADATA').read_text()).get_all('Requires-Dist')
    actual = {Requirement(value).name: Requirement(value).url for value in values
              if not Requirement(value).marker}
    base = 'git+https://github.com/microsoft/amplifier-foundation@main'
    assert actual['amplifier-foundation'] == base
    assert actual['amplifier-module-hooks-session-naming'] == base + '#subdirectory=modules/hooks-session-naming'
    authored = tomllib.loads((root / 'pyproject.toml').read_text())['project']['dependencies']
    # Platform markers are runtime requirements too; only optional extras are absent.
    assert {Requirement(value) for value in values
            if not Requirement(value).marker or 'extra' not in str(Requirement(value).marker)} == {
        Requirement(value) for value in authored}
    assert not (source / 'amplifier_web/release-source.json').exists()
    assert not (source / 'amplifier_web/static').exists()


def test_release_workflow_stages_source_only_after_candidate_verification():
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/release.yml').read_text())
    steps = workflow['jobs']['prepare']['steps']
    build = next(step for step in steps if step.get('name') == 'Build and verify distributions')
    commands = build['run']
    assert commands.index('verify-candidate') < commands.index('stage-source') < commands.index('uv build')
    assert '--candidate "$RELEASE_CANDIDATE"' in commands
    assert '--repository "$RELEASE_REPOSITORY" --revision "$RELEASE_REVISION"' in commands
    assert build['env']['RELEASE_REPOSITORY'] == '${{ github.repository }}'
    assert build['env']['RELEASE_REVISION'] == '${{ steps.release.outputs.revision }}'


def test_released_sdist_rebuilds_complete_ui_without_node_or_network(tmp_path, request):
    """Exercise the real build backend and policy, outside the source checkout."""
    pytest.importorskip('hatchling.build')
    root = Path(__file__).parents[1]
    record = root / 'amplifier_web/release-source.json'
    original = record.read_bytes() if record.exists() else None
    request.addfinalizer(lambda: record.write_bytes(original) if original is not None else record.unlink(missing_ok=True))
    revision = git(root, 'rev-parse', 'HEAD')
    version = release.version_at(root)
    release.stage_source(root, 'microsoft/amplifier-unified', revision, version)
    expected_record = record.read_bytes()
    dist = tmp_path / 'dist'
    dist.mkdir()
    empty_path = tmp_path / 'empty-path'
    empty_path.mkdir()
    builder = tmp_path / 'build.py'
    builder.write_text('''import os, shutil, socket, subprocess, sys
from hatchling.build import build_sdist, build_wheel
os.environ["PATH"] = sys.argv[3]
assert all(shutil.which(name) is None for name in ("node", "npm", "git"))
def deny(event, args):
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn"}:
        raise RuntimeError("Build attempted network or an external process: " + event)
sys.addaudithook(deny)
for probe in (lambda: socket.create_connection(("127.0.0.1", 9)),
              lambda: subprocess.run([sys.executable, "-V"])):
    try:
        probe()
    except RuntimeError:
        pass
    else:
        raise AssertionError("Build isolation probe was not denied")
print((build_sdist if sys.argv[1] == "sdist" else build_wheel)(sys.argv[2]))
''')
    command = [sys.executable, '-I', str(builder)]
    direct = tmp_path / 'direct-wheel'
    direct.mkdir()
    subprocess.run([*command, 'wheel', str(direct), str(empty_path)], cwd=root,
                   check=True, capture_output=True, text=True, timeout=120)
    subprocess.run([*command, 'sdist', str(dist), str(empty_path)], cwd=root,
                   check=True, capture_output=True, text=True, timeout=120)
    extracted = tmp_path / 'extracted'
    with tarfile.open(next(dist.glob('*.tar.gz'))) as archive:
        archive.extractall(extracted, filter='data')
    source = next(extracted.iterdir())
    assert not (source / '.git').exists()
    assert (source / 'amplifier_web/release-source.json').read_bytes() == expected_record
    subprocess.run([*command, 'wheel', str(dist), str(empty_path)], cwd=source,
                   check=True, capture_output=True, text=True, timeout=120)
    with zipfile.ZipFile(next(direct.glob('*.whl'))) as initial, zipfile.ZipFile(next(dist.glob('*.whl'))) as rebuilt:
        assert initial.read('amplifier_web/release-source.json') == expected_record
        assert {name: initial.read(name) for name in initial.namelist()} == {name: rebuilt.read(name) for name in rebuilt.namelist()}
    release.verify_dist(root, dist, version, 'microsoft/amplifier-unified', revision)
    published = dict(line.split() for line in (dist / 'SHA256SUMS').read_text().splitlines())
    expected = {next(dist.glob('*.whl')).name, next(dist.glob('*.tar.gz')).name,
                f'amplifier-application-{version}.zip'}
    assert set(published.values()) == expected and len(published) == 3
    for digest, name in published.items():
        assert hashlib.sha256((dist / name).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize('kind', ['wheel', 'source'])
def test_release_rejects_ci_checkout_files_before_checksumming(repository, kind):
    dist = distributions(repository)
    name = '.ci/recipes/README.md'
    if kind == 'wheel':
        with zipfile.ZipFile(next(dist.glob('*.whl')), 'a') as archive:
            archive.writestr(name, 'CI dependency fixture')
    else:
        target = next(dist.glob('*.tar.gz'))
        with tarfile.open(target) as archive:
            members = [(entry, archive.extractfile(entry).read()) for entry in archive.getmembers()]
        with tarfile.open(target, 'w:gz') as archive:
            for entry, data in members:
                archive.addfile(entry, io.BytesIO(data))
            entry = tarfile.TarInfo('amplifier_unified-1.2.3/' + name)
            data = b'CI dependency fixture'
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    with pytest.raises(ValueError, match='CI checkout'):
        release.verify_dist(repository, dist, '1.2.3')
    assert not (dist / 'SHA256SUMS').exists()


def test_real_sdist_build_excludes_untracked_ci_checkouts(repository):
    """Reproduce release checkout contamination with the actual build policy."""
    uv = shutil.which('uv')
    if not uv:
        pytest.skip('uv is required for the real source-distribution build')
    project = Path(__file__).parents[1]
    for name in ('pyproject.toml', '.gitignore'):
        shutil.copyfile(project / name, repository / name)
    for name in ('scripts/scheduling_build_hook.py', 'scripts/scheduling_delivery.py',
                 'scripts/shell_sdk_delivery.py', 'components/shell-sdk.source.json',
                 'components/scheduling.source.json', 'components/worktrees.source.json',
                 'components/portability.source.json', 'components/operations.source.json',
                 'components/workspace-metadata.source.json', 'components/kernels.source.json',
                 'components/outputs.source.json', 'components/publishing.source.json',
                 'components/recall.source.json', 'components/status-emitter.source.json'):
        target = repository / name; target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project / name, target)
    for component in ('scheduling', 'worktrees', 'portability', 'workspace-metadata', 'outputs', 'publishing', 'recall'):
        shutil.copytree(project / f'components/{component}-delivery',
                        repository / f'components/{component}-delivery')
    shutil.copytree(project / 'amplifier_operations', repository / 'amplifier_operations')
    shutil.copytree(project / 'amplifier_kernels', repository / 'amplifier_kernels')
    shutil.copytree(project / 'amplifier_web/status_protocol', repository / 'amplifier_web/status_protocol')
    for name in ('packages/shell-sdk', 'examples/shell-controls'):
        shutil.copytree(project / name, repository / name)
    (repository / 'README.md').write_text('Package build fixture')
    for dependency in ('loop-live', 'recipes'):
        checkout = repository / '.ci' / dependency
        checkout.mkdir(parents=True)
        (checkout / 'README.md').write_text('Untracked CI dependency fixture')
    dist = repository / 'built'
    subprocess.run([uv, 'build', '--sdist', '--out-dir', str(dist)], cwd=repository,
                   check=True, capture_output=True, text=True, timeout=120)
    with tarfile.open(next(dist.glob('*.tar.gz'))) as archive:
        names = archive.getnames()
    assert any(name.endswith('/amplifier_web/__init__.py') for name in names)
    assert not any('/.ci/' in name for name in names), names


@pytest.mark.parametrize('published',[True,False])
def test_release_publish_is_rerunnable_without_moving_tags_or_replacing_published_assets(repository,monkeypatch,published):
    dist=distributions(repository);revision=git(repository,'rev-parse','HEAD');calls=[]
    def run(*args,**kwargs):
        if args[:2] == ('git', 'show'): return git(repository, 'show', args[2])
        calls.append(args)
        if args[:3]==('git','rev-parse','HEAD'):return revision
        if args[:2]==('git','ls-remote'):return revision+'\trefs/tags/v1.2.3'
        if args[:3]==('gh','release','list'):return json.dumps([{'tagName':'v1.2.3','isDraft':not published},{'tagName':'v2.0.0','isDraft':False}])
        return ''
    monkeypatch.setattr(release,'run',run)
    release.publish(repository,'example/app','v1.2.3',revision,dist)
    assert not any(call[:2]==('git','push') for call in calls)
    if published:assert not any(call[:3] in {('gh','release','upload'),('gh','release','edit')} for call in calls)
    else:assert calls[-1][-1]=='--latest=false'


def test_release_never_moves_a_remote_tag(repository,monkeypatch):
    dist=distributions(repository);revision=git(repository,'rev-parse','HEAD');calls=[]
    def run(*args,**kwargs):
        if args[:2] == ('git', 'show'): return git(repository, 'show', args[2])
        calls.append(args)
        return revision if args[:2]==('git','rev-parse') else 'b'*40+'\trefs/tags/v1.2.3'
    monkeypatch.setattr(release,'run',run)
    with pytest.raises(ValueError,match='refusing to move'):release.publish(repository,'example/app','v1.2.3',revision,dist)
    assert len(calls)==3


def test_new_release_publishes_only_after_draft_assets_are_uploaded(repository,monkeypatch):
    promote(repository)
    dist=distributions(repository);revision=git(repository,'rev-parse','HEAD');calls=[]
    def run(*args,**kwargs):
        if args[:2] == ('git', 'show'): return git(repository, 'show', args[2])
        calls.append(args)
        if args[:3]==('git','rev-parse','HEAD'):return revision
        if args[:3]==('gh','release','list'):return '[]'
        return ''
    monkeypatch.setattr(release,'run',run)
    release.publish(repository,'example/app','v1.2.3',revision,dist)
    mutations=[call for call in calls if call[:2]==('git','push') or call[:3] in {('gh','release','create'),('gh','release','upload'),('gh','release','edit')}]
    assert [call[1] if call[0]=='git' else call[2] for call in mutations]==['push','create','upload','edit']
    assert '--draft' in mutations[1] and '--verify-tag' in mutations[1]
    assert '--notes-file' in mutations[1] and '--generate-notes' not in mutations[1]
    assert mutations[1][mutations[1].index('--title') + 1] == 'Amplifier 1.2.3'
    body = (dist/'RELEASE_NOTES.md').read_text()
    assert body.startswith('**[Download Amplifier](https://microsoft.github.io/amplifier/)**')
    assert '(https://github.com/example/app/blob/main/docs/INSTALL.md)' in body
    assert '(https://github.com/example/app/blob/main/docs/RESET.md)' in body
    assert body.endswith(release.release_notes(repository, '1.2.3'))  # Keep all authored guidance.
    assert 'What to do:' in body
    assert '/releases/latest/download/' not in body  # The bridge is not the current installer.
    assert '--draft=false' in mutations[-1] and '--latest=true' in mutations[-1]
    assert not any('--force' in call for call in calls)


@pytest.mark.parametrize('remote_tag', ['absent', 'matching', 'different'])
def test_shallow_publication_preserves_remote_tag_identity(repository, monkeypatch, remote_tag):
    earlier = git(repository, 'rev-parse', 'HEAD')
    promote(repository)
    (repository / 'README.md').write_text('The already-qualified release commit')
    git(repository, 'add', '.'); git(repository, 'commit', '-m', 'candidate')
    revision = git(repository, 'rev-parse', 'HEAD')
    if remote_tag != 'absent':
        git(repository, 'tag', 'v1.2.3', revision if remote_tag == 'matching' else earlier)
    remote = repository / 'remote.git'
    git(repository, 'clone', '--bare', str(repository), str(remote))
    shallow = repository / 'publisher'
    git(repository, 'clone', '--depth=1', '--no-tags', remote.as_uri(), str(shallow))
    git(shallow, 'checkout', '--detach', revision)
    assert git(shallow, 'rev-parse', '--is-shallow-repository') == 'true'
    assert git(shallow, 'rev-list', '--count', 'HEAD') == '1'
    assert git(shallow, 'tag', '--list') == ''
    calls = []
    original_run = release.run

    def run(*args, **kwargs):
        if args[0] == 'gh':
            calls.append(args)
            return '[]' if args[:3] == ('gh', 'release', 'list') else ''
        return original_run(*args, **kwargs)

    monkeypatch.setattr(release, 'run', run)
    dist = distributions(shallow)
    if remote_tag == 'different':
        with pytest.raises(ValueError, match='refusing to move an immutable tag'):
            release.publish(shallow, 'example/app', 'v1.2.3', revision, dist)
        assert git(remote, 'rev-parse', 'v1.2.3^{commit}') == earlier
        assert not calls
    else:
        release.publish(shallow, 'example/app', 'v1.2.3', revision, dist)
        assert git(remote, 'rev-parse', 'v1.2.3^{commit}') == revision
        assert calls[-1][-2:] == ('--draft=false', '--latest=true')
    assert git(shallow, 'rev-parse', 'HEAD') == revision


def test_invalid_package_never_creates_a_tag_or_release(repository,monkeypatch):
    dist=distributions(repository);revision=git(repository,'rev-parse','HEAD');calls=[]
    (repository/'amplifier_web/static/assets/app.js').write_text('unvalidated bytes')
    def run(*args,**kwargs):
        if args[:2] == ('git', 'show'): return git(repository, 'show', args[2])
        calls.append(args); return revision
    monkeypatch.setattr(release,'run',run)
    with pytest.raises(ValueError,match='validated frontend bytes'):
        release.publish(repository,'example/app','v1.2.3',revision,dist)
    assert calls==[('git','rev-parse','HEAD'), ('git','rev-parse','HEAD')]


def test_release_notes_preserve_unicode_with_non_utf8_default(repository, monkeypatch):
    path = repository / 'amplifier_web/release-notes.json'
    entry = {
        'version': '1.2.3', 'title': 'Clearer “Updates”',
        'changes': ['Keep café names — and 日本語 — intact.'],
        'notices': [{'id': 'settings', 'title': 'Check “Settings”',
                     'detail': 'Your résumé stays unchanged.', 'action': 'Choose “Continue”.'}],
    }
    path.write_text(json.dumps({'schemaVersion': 1, 'releases': [entry]}, ensure_ascii=False),
                    encoding='utf-8')
    authored = path.read_bytes()
    read_text = Path.read_text

    def windows_read_text(self, encoding=None, errors=None, **kwargs):
        # Decode real bytes as Windows does when the caller omits an encoding.
        return read_text(self, encoding=encoding or 'cp1252', errors=errors, **kwargs)

    monkeypatch.setattr(Path, 'read_text', windows_read_text)
    assert release.release_notes(repository, '1.2.3') == (
        '## Clearer “Updates”\n\n### High-impact changes\n\n**Check “Settings”**\n\n'
        'Your résumé stays unchanged.\n\n**What to do:** Choose “Continue”.\n\n'
        '### Changes\n\n- Keep café names — and 日本語 — intact.\n'
    )
    assert path.read_bytes() == authored


def test_release_requires_notes_for_exact_version_before_any_mutation(repository,monkeypatch):
    dist=distributions(repository);revision=git(repository,'rev-parse','HEAD');calls=[]
    path=repository/'amplifier_web/release-notes.json'
    path.write_text(path.read_text().replace('1.2.3','1.2.2'))
    monkeypatch.setattr(release,'run',lambda *args,**kwargs:calls.append(args) or revision)
    with pytest.raises(ValueError,match='published version'):
        release.publish(repository,'example/app','v1.2.3',revision,dist)
    assert calls==[('git','rev-parse','HEAD')]


def test_release_detects_unpacked_or_stale_notes(repository):
    dist=distributions(repository)
    path=repository/'amplifier_web/release-notes.json'
    path.write_text(path.read_text().replace('A useful change.','An additional change.'))
    with pytest.raises(ValueError,match='validated source/assets'):
        release.verify_dist(repository,dist,'1.2.3')


def test_historical_release_rerun_before_notes_supported(tmp_path):
    assert release.release_notes(tmp_path,'0.11.2') is None
    with pytest.raises(ValueError,match='required'):release.release_notes(tmp_path,'0.11.3')
