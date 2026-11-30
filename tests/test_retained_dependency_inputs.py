"""Original universal-lock wheels supplement a delivery without changing it."""
import copy
import hashlib
import io
from pathlib import Path
import sys
import subprocess
import json
import zipfile

import pytest
from packaging.tags import Tag

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import retained_dependency_inputs as subject


def wheel(name='demo', tag='py3-none-any', *, metadata_name=None, version='1.0'):
    filename = f'{name}-{version}-{tag}.whl'
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr(f'{name}-{version}.dist-info/METADATA',
                        f'Metadata-Version: 2.1\nName: {metadata_name or name}\nVersion: {version}\n'
                        'Requires-Dist: child; sys_platform == "darwin"\n')
    data = stream.getvalue()
    package = {'name': name, 'version': version, 'source': {'registry': 'https://pypi.org/simple'},
               'wheels': [{'url': 'https://files.pythonhosted.org/packages/' + filename,
                           'hash': 'sha256:' + hashlib.sha256(data).hexdigest()}]}
    return package, filename, data


@pytest.fixture
def acquisition(tmp_path, monkeypatch):
    output = tmp_path / 'delivery'; output.mkdir()
    calls, payloads = [], {}
    def fetch(url, *, timeout):
        assert timeout == 120
        calls.append(url)
        return io.BytesIO(payloads[url])
    monkeypatch.setattr(subject, 'urlopen', fetch)
    monkeypatch.setattr(subject.native, 'urlopen', fetch)
    monkeypatch.setattr(subject.native, 'sys_tags', lambda: iter([Tag('cp313', 'cp313', 'win_amd64'), Tag('py3', 'none', 'any')]))
    return output, calls, payloads


def test_complete_registry_rows_keep_original_metadata_and_mark_non_native(acquisition):
    output, calls, payloads = acquisition
    ordinary, ordinary_name, ordinary_bytes = wheel()
    foreign, foreign_name, foreign_bytes = wheel('platform_only', 'cp313-cp313-macosx_11_0_arm64')
    foreign['resolution-markers'] = ['sys_platform == "darwin"']
    lock = {'requires-python': '>=3.13', 'resolution-markers': ['sys_platform == "darwin"', 'sys_platform != "darwin"'],
            'package': [ordinary, foreign, {'name': 'authored', 'source': {'git': 'https://example.test/repo'}}]}
    before = copy.deepcopy(lock)
    for package, data in [(ordinary, ordinary_bytes), (foreign, foreign_bytes)]:
        payloads[package['wheels'][0]['url']] = data
    rows = subject.merge_registry_wheels(lock, output)
    assert [(r['package'], r['role']) for r in rows] == [('demo', 'native'), ('platform_only', 'resolver-metadata')]
    assert len(calls) == 2 and lock == before
    assert (output / ordinary_name).read_bytes() == ordinary_bytes
    assert (output / foreign_name).read_bytes() == foreign_bytes
    for row in rows:
        assert row['url'] in calls and row['reused'] is False and '_package' not in row
        assert subject.native.read_wheel(output / row['filename']).requirements[0].marker is not None
    assert sorted(p.name for p in output.iterdir()) == sorted([ordinary_name, foreign_name])


def test_native_wheel_is_preferred_and_uses_existing_downloader(acquisition, monkeypatch):
    output, calls, payloads = acquisition
    native, filename, data = wheel(tag='cp313-cp313-win_amd64')
    foreign, _, _ = wheel(tag='cp313-cp313-macosx_11_0_arm64')
    native['wheels'] = foreign['wheels'] + native['wheels']
    payloads[native['wheels'][1]['url']] = data
    original = subject.native.download_wheel
    delegated = []
    def download(package, stage, cache):
        delegated.append(package)
        return original(package, stage, cache)
    monkeypatch.setattr(subject.native, 'download_wheel', download)
    result = subject.merge_registry_wheels({'package': [native]}, output)
    assert result[0]['filename'] == filename and result[0]['role'] == 'native'
    assert delegated == [native] and calls == [native['wheels'][1]['url']]


@pytest.mark.parametrize('tag', ['py3-none-any', 'cp313-cp313-macosx_11_0_arm64'])
def test_identical_existing_wheel_is_verified_and_reused_without_fetch(acquisition, tag):
    output, calls, _ = acquisition
    package, filename, data = wheel(tag=tag)
    (output / filename).write_bytes(data)
    result = subject.merge_registry_wheels({'package': [package]}, output)
    assert result[0]['reused'] is True and calls == []
    assert (output / filename).read_bytes() == data


def test_conflicting_existing_bytes_prevent_every_download(acquisition):
    output, calls, _ = acquisition
    first, _, _ = wheel('first')
    package, filename, _ = wheel()
    (output / filename).write_bytes(b'preserve original different bytes')
    with pytest.raises(ValueError, match='differs from retained lock'):
        subject.merge_registry_wheels({'package': [first, package]}, output)
    assert calls == [] and (output / filename).read_bytes() == b'preserve original different bytes'


@pytest.mark.parametrize('tag', ['py3-none-any', 'cp313-cp313-macosx_11_0_arm64'])
def test_actual_metadata_identity_is_required_even_with_matching_locked_hash(acquisition, tag):
    output, calls, payloads = acquisition
    package, _, data = wheel(tag=tag, metadata_name='other')
    payloads[package['wheels'][0]['url']] = data
    with pytest.raises(ValueError, match='metadata identity differ'):
        subject.merge_registry_wheels({'package': [package]}, output)
    assert len(calls) == 1 and not list(output.iterdir())


@pytest.mark.parametrize('tag', ['py3-none-any', 'cp313-cp313-macosx_11_0_arm64'])
def test_bad_download_hash_is_never_published_and_stage_is_removed(acquisition, tag):
    output, calls, payloads = acquisition
    package, _, _ = wheel(tag=tag)
    payloads[package['wheels'][0]['url']] = b'changed response'
    with pytest.raises(ValueError, match='differs'):
        subject.merge_registry_wheels({'package': [package]}, output)
    assert len(calls) == 1 and not list(output.iterdir())


@pytest.mark.parametrize('change', ['credentials', 'http', 'query', 'hash', 'name', 'version'])
def test_all_locked_wheel_candidates_validated_before_acquisition(acquisition, change):
    output, calls, _ = acquisition
    package, _, _ = wheel()
    foreign, _, _ = wheel(tag='cp313-cp313-macosx_11_0_arm64')
    bad = foreign['wheels'][0]
    if change == 'credentials': bad['url'] = bad['url'].replace('https://', 'https://secret@')
    if change == 'http': bad['url'] = bad['url'].replace('https:', 'http:')
    if change == 'query': bad['url'] += '?token=secret'
    if change == 'hash': bad['hash'] = 'sha256:unlocked'
    if change == 'name': bad['url'] = bad['url'].replace('/demo-', '/other-')
    if change == 'version': bad['url'] = bad['url'].replace('-1.0-', '-2.0-')
    package['wheels'].append(bad)
    with pytest.raises(ValueError):
        subject.merge_registry_wheels({'package': [package]}, output)
    assert calls == [] and not list(output.iterdir())


def test_missing_original_wheels_never_builds_or_synthesizes_metadata(acquisition):
    output, calls, _ = acquisition
    package, _, _ = wheel()
    package['wheels'] = []
    package['sdist'] = {'url': 'https://example.test/demo.tar.gz', 'hash': 'sha256:' + 'a' * 64}
    with pytest.raises(ValueError, match='no original locked wheel'):
        subject.merge_registry_wheels({'package': [package]}, output)
    assert calls == [] and not list(output.iterdir())


def test_existing_filename_race_never_overwrites(acquisition, monkeypatch):
    output, _, payloads = acquisition
    package, filename, data = wheel()
    payloads[package['wheels'][0]['url']] = data
    original = subject.os.link
    def raced(source, destination):
        destination.write_bytes(b'concurrent owner')
        original(source, destination)
    monkeypatch.setattr(subject.os, 'link', raced)
    with pytest.raises(ValueError, match='differs from retained lock'):
        subject.merge_registry_wheels({'package': [package]}, output)
    assert (output / filename).read_bytes() == b'concurrent owner'
    assert list(output.iterdir()) == [output / filename]


def test_metadata_cache_is_hash_checked_and_reused_without_fetch(acquisition, tmp_path):
    output, calls, _ = acquisition
    package, filename, data = wheel(tag='cp313-cp313-macosx_11_0_arm64')
    cache = tmp_path / 'cache'; cache.mkdir()
    (cache / filename).write_bytes(data)
    result = subject.merge_registry_wheels({'package': [package]}, output, cache)
    assert result[0]['role'] == 'resolver-metadata' and calls == []
    assert (output / filename).read_bytes() == data


def test_conflicting_same_filename_lock_hashes_refused_before_acquisition(acquisition):
    output, calls, _ = acquisition
    package, _, _ = wheel()
    changed = copy.deepcopy(package)
    changed['wheels'][0]['hash'] = 'sha256:' + 'a' * 64
    with pytest.raises(ValueError, match='Conflicting original lock hashes'):
        subject.merge_registry_wheels({'package': [package, changed]}, output)
    assert calls == []


@pytest.fixture
def exact_backend_sources(tmp_path):
    project = tmp_path / 'project'; project.mkdir()
    checkout = project / 'retained-sources' / 'original'; checkout.mkdir(parents=True)
    repository = 'https://github.com/microsoft/test-original'
    def git(*args):
        return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()
    git('init', '--quiet')
    git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.test')
    git('remote', 'add', 'origin', repository)
    for sub, requires in [('', ['hatchling>=1.21', 'wheel; python_version >= "3.13"']),
                          ('modules/nested', ['setuptools>=70', 'setuptools-scm>=8'])]:
        folder = checkout / sub; folder.mkdir(parents=True, exist_ok=True)
        (folder / 'pyproject.toml').write_text('[build-system]\nrequires = ' + json.dumps(requires) + '\n')
    git('add', '.'); git('commit', '--quiet', '-m', 'Original declarations')
    revision = git('rev-parse', 'HEAD')
    binding = {'package': 'original', 'version': '1.0', 'repository': repository,
               'revision': revision, 'subdirectory': 'modules/nested',
               'checkout': 'retained-sources/original',
               'directory': 'retained-sources/original/modules/nested'}
    return project, checkout, repository, revision, binding


def test_backend_records_reuse_original_declarations_for_every_source_kind(exact_backend_sources, monkeypatch, tmp_path):
    project, checkout, repository, revision, binding = exact_backend_sources
    acquired = []
    def acquire(url, commit, cache):
        acquired.append((url, commit, cache)); return checkout
    monkeypatch.setattr(subject.native, 'acquire_checkout', acquire)
    lock = {'package': [
        {'name': 'root', 'source': {'virtual': '.'}},
        {'name': 'registry', 'source': {'registry': 'https://pypi.org/simple'}},
        {'name': 'git-package', 'version': '1.0', 'source': {'git': repository + '?branch=main#' + revision}},
        {'name': 'original', 'version': '1.0', 'source': {'directory': binding['directory']}},
    ]}
    before = copy.deepcopy(lock)
    records = subject.backend_source_records(lock, [binding], project, tmp_path / 'cache')
    assert acquired == [(repository, revision, tmp_path / 'cache')]
    assert len(records) == 1 and records[0]['revision'] == revision
    assert records[0]['packages'] == [{'path': '.', 'extras': []}, {'path': 'modules/nested', 'extras': []}]
    assert lock == before
    # Exercise the existing owner, including original version ranges/markers.
    import windows_dependency_delivery
    (tmp_path / 'runtime-sources.json').write_text(json.dumps({'sources': records}))
    requirements, evidence = windows_dependency_delivery.backend_requirements(tmp_path)
    assert requirements == ['hatchling>=1.21', 'setuptools-scm>=8', 'setuptools>=70', 'wheel; python_version >= "3.13"']
    assert [row['package'] for row in evidence] == ['.', 'modules/nested']


def test_backend_git_subdirectory_is_retained(exact_backend_sources, monkeypatch, tmp_path):
    project, checkout, repository, revision, _ = exact_backend_sources
    monkeypatch.setattr(subject.native, 'acquire_checkout', lambda *_: checkout)
    lock = {'package': [{'name': 'nested', 'version': '1.0', 'source': {
        'git': repository + '?subdirectory=modules%2Fnested#' + revision}}]}
    records = subject.backend_source_records(lock, [], project, tmp_path / 'cache')
    assert records[0]['packages'] == [{'path': 'modules/nested', 'extras': []}]


@pytest.mark.parametrize('defect', ['missing-binding', 'directory-escape', 'changed-subdirectory', 'wrong-version', 'duplicate-binding', 'changed-head', 'dirty-declaration', 'wrong-origin'])
def test_backend_directory_binding_refusals_preserve_source(exact_backend_sources, tmp_path, defect):
    project, checkout, repository, revision, binding = exact_backend_sources
    lock = {'package': [{'name': 'original', 'version': '1.0', 'source': {'directory': binding['directory']}}]}
    bindings = [binding]
    if defect == 'missing-binding': bindings = []
    if defect == 'directory-escape':
        binding['checkout'] = '../outside'
    if defect == 'changed-subdirectory': binding['subdirectory'] = 'different'
    if defect == 'wrong-version': binding['version'] = '2.0'
    if defect == 'duplicate-binding': bindings.append(copy.deepcopy(binding))
    if defect == 'changed-head': binding['revision'] = 'a' * 40
    if defect == 'dirty-declaration': (checkout / 'pyproject.toml').write_text('changed')
    if defect == 'wrong-origin': binding['repository'] = 'https://github.com/microsoft/other'
    with pytest.raises(ValueError):
        subject.backend_source_records(lock, bindings, project, tmp_path / 'cache')


@pytest.mark.parametrize('source', [{'editable': 'somewhere'}, {'virtual': 'other'}, {'git': 'https://github.com/microsoft/example#main'}])
def test_backend_unknown_or_moving_sources_never_acquired(tmp_path, monkeypatch, source):
    def forbidden(*args): raise AssertionError('Acquisition must not begin')
    monkeypatch.setattr(subject.native, 'acquire_checkout', forbidden)
    with pytest.raises(ValueError):
        subject.backend_source_records({'package': [{'name': 'bad', 'version': '1.0', 'source': source}]}, [], tmp_path, tmp_path / 'cache')
