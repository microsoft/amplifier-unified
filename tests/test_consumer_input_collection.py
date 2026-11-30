"""Build-time source/lock evidence must survive into exact offline inputs."""
from __future__ import annotations

import json
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile
from types import SimpleNamespace
from contextlib import contextmanager

import pytest
from packaging.requirements import Requirement
from packaging.tags import Tag

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from collect_consumer_inputs import freeze_sources, git_spec, observe_sources, prepare_project, sha256, validate_overrides
from materialize_consumer_inputs import acquire_checkout, binding_inputs, download_wheel, materialize, native_wheel, select_packages

SHA = 'a' * 40
URL = 'https://github.com/microsoft/example'
URI = 'git+' + URL + '@main'


@pytest.mark.asyncio
async def test_collection_keeps_owner_context_through_async_preparation_and_restores_on_failure(monkeypatch):
    import collect_consumer_inputs as module
    events = []
    @contextmanager
    def owner():
        events.append('enter')
        try:
            yield
        finally:
            events.append('restore')
    async def prepare(**kwargs):
        assert events == ['enter']
        raise RuntimeError('preparation failed')
    monkeypatch.setattr(module, 'collection_owner', owner)
    monkeypatch.setattr(module, '_collect', prepare)
    with pytest.raises(RuntimeError, match='preparation failed'):
        await module.collect()
    assert events == ['enter', 'restore']


def test_uv_lock_git_identity_requires_commit_and_unambiguous_safe_path():
    assert git_spec(URL + '?rev=main&subdirectory=modules%2Ftool#' + SHA) == {
        'url': URL, 'ref': 'main', 'revision': SHA, 'subdirectory': 'modules/tool'}
    for value in (URL + '?rev=main', URL + '?rev=main&branch=other#' + SHA,
                  URL + '?subdirectory=..%2Fbad#' + SHA, 'https://token@github.com/a/b#' + SHA):
        with pytest.raises(ValueError):
            git_spec(value)


def test_overrides_preserve_authored_commit_and_allow_exact_unversioned_selector():
    assert validate_overrides([{'uri': 'git+' + URL, 'revision': SHA, 'reason': 'Reviewed candidate'}])
    with pytest.raises(ValueError, match='immutable'):
        validate_overrides([{'uri': 'git+' + URL + '@' + 'b' * 40, 'revision': SHA, 'reason': 'candidate'}])
    with pytest.raises(ValueError, match='reason'):
        validate_overrides([{'uri': URI, 'revision': SHA, 'reason': ''}])


def test_freeze_keeps_authored_aliases_and_rejects_inconsistent_revision():
    rows = [{'uri': URI + '#subdirectory=one', 'revision': SHA},
            {'uri': URI + '#subdirectory=two', 'revision': SHA},
            {'uri': 'git+' + URL, 'revision': SHA}]
    frozen = freeze_sources({'authored_sources': rows})
    assert {row['uri'] for row in frozen} == {URI, 'git+' + URL}
    assert {row['revision'] for row in frozen} == {SHA}
    rows[1]['revision'] = 'b' * 40
    with pytest.raises(ValueError, match='resolved differently'):
        freeze_sources({'authored_sources': rows})


@pytest.mark.asyncio
async def test_frozen_collection_refuses_new_moving_source_before_resolution(monkeypatch):
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    async def unexpected(self, uri):
        pytest.fail('Frozen native build must not resolve an unknown source')
    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', unexpected)
    with observe_sources({}, {}, frozen=True), pytest.raises(ValueError, match='outside the frozen selection'):
        await resolver.SimpleSourceResolver.resolve(None, URI)
    assert resolver.SimpleSourceResolver.resolve is unexpected


@pytest.mark.asyncio
async def test_collection_observes_exact_authored_selector_and_restores_resolver(tmp_path, monkeypatch):
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    calls = []
    async def ordinary(self, uri):
        calls.append(uri)
        return SimpleNamespace(source_root=tmp_path)
    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', ordinary)
    records = {}
    authored = 'git+' + URL  # No inferred @main alias may be produced.
    override = validate_overrides([{'uri': authored, 'revision': SHA, 'reason': 'candidate'}])
    with observe_sources(override, records):
        await resolver.SimpleSourceResolver.resolve(None, authored + '#subdirectory=behaviors')
    assert calls == ['git+' + URL + '@' + SHA + '#subdirectory=behaviors']
    assert list(records) == [authored + '#subdirectory=behaviors']
    assert records[authored + '#subdirectory=behaviors']['revision'] == SHA
    assert resolver.SimpleSourceResolver.resolve is ordinary
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': 'b' * 40, 'git_url': URL}))
    with observe_sources(override, {}), pytest.raises(ValueError, match='explicitly selected commit'):
        await resolver.SimpleSourceResolver.resolve(None, authored)
    assert resolver.SimpleSourceResolver.resolve is ordinary


def wheel_row(name='demo', tag='py3-none-any', digest='1' * 64):
    filename = f'{name}-1.0-{tag}.whl'
    return {'name': name, 'version': '1.0', 'source': {'registry': 'https://pypi.org/simple'},
            'wheels': [{'url': 'https://files.pythonhosted.org/packages/' + filename, 'hash': 'sha256:' + digest}]}


def test_native_wheel_never_falls_back_to_sdist_or_other_architecture():
    package = wheel_row(tag='cp313-cp313-win_arm64')
    package['sdist'] = {'url': 'https://example.org/demo.tar.gz'}
    with pytest.raises(ValueError, match='No native prebuilt'):
        native_wheel(package, [Tag('cp313', 'cp313', 'manylinux_2_28_x86_64')])
    assert native_wheel(wheel_row(), [Tag('py3', 'none', 'any')])[0] == 'demo-1.0-py3-none-any.whl'


def test_cached_wheel_hash_is_verified_before_copy(tmp_path):
    cache, output = tmp_path / 'cache', tmp_path / 'output'
    cache.mkdir(); output.mkdir()
    (cache / 'demo-1.0-py3-none-any.whl').write_bytes(b'changed')
    with pytest.raises(ValueError, match='Cached wheel differs'):
        download_wheel(wheel_row(), output, cache)
    assert not list(output.iterdir())


def sdist_bytes(*, link=False):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        item = tarfile.TarInfo('demo-1.0/README')
        if link:
            item.type = tarfile.SYMTYPE; item.linkname = '/elsewhere'
            archive.addfile(item)
        else:
            data = b'exact selected source'; item.size = len(data)
            archive.addfile(item, io.BytesIO(data))
    return stream.getvalue()


def test_missing_native_wheel_is_built_from_hash_bound_source_only(tmp_path, monkeypatch):
    import hashlib
    import materialize_consumer_inputs as module
    output = tmp_path / 'wheels'; output.mkdir()
    data = sdist_bytes()
    package = {'name': 'demo', 'version': '1.0', 'wheels': [],
               'sdist': {'url': 'https://example.org/demo.tar.gz', 'hash': 'sha256:' + hashlib.sha256(data).hexdigest()}}
    monkeypatch.setattr(module, 'urlopen', lambda *a, **k: io.BytesIO(data))
    def build(command, **kwargs):
        source = Path(command[-1])
        assert (source / 'README').read_bytes() == b'exact selected source'
        assert '--no-sources' in command
        dest = Path(command[command.index('--out-dir') + 1]); dest.mkdir()
        with zipfile.ZipFile(dest / 'demo-1.0-py3-none-any.whl', 'w') as wheel:
            wheel.writestr('demo-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n')
            wheel.writestr('demo-1.0.dist-info/WHEEL', 'Wheel-Version: 1.0\nTag: py3-none-any\n')
    monkeypatch.setattr(module.subprocess, 'run', build)
    receipt = module.registry_input(package, output, 'uv')
    assert receipt['acquisition']['sha256'] == hashlib.sha256(data).hexdigest()
    assert receipt['sha256'] == sha256(receipt['path'])
    package['name'] = 'amplifier-core'
    with pytest.raises(ValueError, match='published native wheel'):
        module.registry_input(package, output, 'uv')


def test_mac_crypto_source_build_binds_native_static_libraries(tmp_path, monkeypatch):
    import materialize_consumer_inputs as module
    prefix = tmp_path / 'openssl'; (prefix / 'lib').mkdir(parents=True)
    for name in ('libssl.a', 'libcrypto.a'):
        (prefix / 'lib' / name).write_bytes(name.encode())
    monkeypatch.setattr(module.sys, 'platform', 'darwin')
    monkeypatch.setattr(module, 'native_target', lambda: 'darwin-x86_64')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/build/bin/brew')
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *a, **k: str(prefix))
    calls = []
    monkeypatch.setattr(module.subprocess, 'run', lambda command, **kwargs: calls.append(command))
    environment, receipt = module.native_source_environment({'name': 'cryptography'})
    assert environment['OPENSSL_STATIC'] == '1'
    assert environment['OPENSSL_DIR'] == str(prefix)
    assert receipt['target'] == 'darwin-x86_64'
    assert len(receipt['libraries']) == len(calls) == 2
    assert all(command[2:] == ['-verify_arch', 'x86_64'] and Path(command[1]).is_file() for command in calls)
    assert {row['sha256'] for row in receipt['libraries']} == {
        sha256(prefix / 'lib/libssl.a'), sha256(prefix / 'lib/libcrypto.a')}
    (prefix / 'lib/libssl.a').unlink()
    with pytest.raises(ValueError, match='no static OpenSSL'):
        module.native_source_environment({'name': 'cryptography'})
    assert module.native_source_environment({'name': 'other'})[1] is None


@pytest.mark.parametrize('changed', ['hash', 'link', 'url'])
def test_native_source_build_rejects_unverified_archive_before_execution(tmp_path, monkeypatch, changed):
    import hashlib
    import materialize_consumer_inputs as module
    output = tmp_path / 'wheels'; output.mkdir()
    data = sdist_bytes(link=changed == 'link')
    package = {'name': 'demo', 'version': '1.0', 'sdist': {
        'url': 'https://token@example.org/demo.tar.gz' if changed == 'url' else 'https://example.org/demo.tar.gz',
        'hash': 'sha256:' + ('0' * 64 if changed == 'hash' else hashlib.sha256(data).hexdigest())}}
    monkeypatch.setattr(module, 'urlopen', lambda *a, **k: io.BytesIO(data))
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: pytest.fail('Unverified input was executed'))
    with pytest.raises(ValueError):
        module.build_locked_sdist(package, output, 'uv')
    assert not list(output.iterdir())


def test_git_environment_selection_checks_commit_and_origin():
    package = {'name': 'demo', 'version': '1.0', 'source': {'git': URL + '?rev=main#' + SHA}}
    installed = [{'name': 'demo', 'version': '1.0', 'direct_url': {'url': URL, 'vcs_info': {'commit_id': SHA}}}]
    assert select_packages({'package': [package]}, installed, app_wheel=None) == [package]
    installed[0]['direct_url']['vcs_info']['commit_id'] = 'b' * 40
    with pytest.raises(ValueError, match='provenance'):
        select_packages({'package': [package]}, installed, app_wheel=None)


def test_runtime_aliases_only_from_authored_sources_and_requirements(tmp_path):
    receipt = {'path': 'wheel.whl', 'sha256': 'f' * 64, 'revision': SHA,
               'repository': URL, 'subdirectory': 'modules/tool', 'checkout': str(tmp_path)}
    no_ref = 'git+' + URL
    collection = {'profiles': ['work'], 'authored_sources': [{'uri': no_ref + '#subdirectory=behaviors', 'revision': SHA}]}
    bindings, runtime = binding_inputs(collection, {'demo': receipt}, [], [], {(URL, SHA): tmp_path})
    assert {r['uri'] for r in runtime['sources']} == {no_ref, 'git+' + URL + '@' + SHA}
    assert URI not in {r['uri'] for r in runtime['sources']}
    assert bindings[no_ref + '#subdirectory=modules/tool']['wheel_sha256'] == 'f' * 64
    with pytest.raises(ValueError, match='different packages'):
        binding_inputs(collection, {'demo': receipt}, [], [Requirement('demo @ git+' + URL + '@main#subdirectory=other')], {(URL, SHA): tmp_path})
    with pytest.raises(ValueError, match='immutable'):
        binding_inputs(collection, {'demo': receipt}, [], [Requirement('demo @ git+' + URL + '@' + 'b' * 40 + '#subdirectory=modules/tool')], {(URL, SHA): tmp_path})


def test_project_keeps_profile_selection_over_seed_lock(tmp_path):
    wheel = tmp_path / 'app.whl'; wheel.write_bytes(b'stamped app placeholder')
    collection = tmp_path / 'collection.json'
    collection.write_text(json.dumps({'schema_version': 1, 'app': {'wheel': str(wheel), 'wheel_sha256': sha256(wheel)},
        'packages': [{'name': 'demo', 'uri': URI, 'revision': SHA, 'subdirectory': ''}],
        'runtime_roots': ['demo'], 'runtime_sources': {'demo': {'git': URL, 'rev': 'main'}}}))
    seed = tmp_path / 'uv.lock'
    seed.write_text('[[package]]\nname="demo"\nversion="1.0"\nsource={git="' + URL + '?rev=main#' + 'b' * 40 + '"}\n')
    out = tmp_path / 'project'
    receipt = prepare_project(collection=collection, seed_lock=seed, output=out, bootstrap=['pip==26.3'])
    assert receipt['git_selections']['demo']['revision'] == SHA
    assert SHA in (out / 'pyproject.toml').read_text()
    assert (out / 'uv.lock').read_bytes() == seed.read_bytes()
    # A failed provenance check occurs before uv is located or executed.
    collection.write_text('{}')
    with pytest.raises(ValueError, match='collection or build project changed'):
        materialize(project=out, output=tmp_path / 'materialized', uv='does-not-exist')


def test_exact_checkout_reuses_committed_seed_without_copying_dirty_files(tmp_path):
    seed = tmp_path / 'seed'; seed.mkdir()
    subprocess.run(['git', 'init', '-q', str(seed)], check=True)
    subprocess.run(['git', '-C', str(seed), 'config', 'user.email', 'test@example.invalid'], check=True)
    subprocess.run(['git', '-C', str(seed), 'config', 'user.name', 'Test'], check=True)
    (seed / 'tracked').write_text('exact bytes')
    subprocess.run(['git', '-C', str(seed), 'add', 'tracked'], check=True)
    subprocess.run(['git', '-C', str(seed), 'commit', '-qm', 'fixture'], check=True)
    subprocess.run(['git', '-C', str(seed), 'remote', 'add', 'origin', URL], check=True)
    revision = subprocess.check_output(['git', '-C', str(seed), 'rev-parse', 'HEAD'], text=True).strip()
    (seed / 'tracked').write_text('uncommitted change')
    (seed / 'private').write_text('untracked')
    checkout = acquire_checkout(URL, revision, tmp_path / 'owned', seed=seed)
    assert (checkout / 'tracked').read_text() == 'exact bytes'
    assert not (checkout / 'private').exists()


def test_unselected_optional_direct_dependency_needs_no_binding():
    collection = {'profiles': ['work'], 'authored_sources': []}
    wheel = SimpleNamespace(requirements=[Requirement('optional @ git+' + URL + '@main ; extra == "optional"')])
    bindings, sources = binding_inputs(collection, {}, [wheel], [], {})
    assert not bindings and not sources['sources']
    with pytest.raises(ValueError, match='no exact Git wheel'):
        binding_inputs(collection, {}, [], [Requirement('optional @ git+' + URL + '@main')], {})


def test_windows_collection_uses_private_native_owner_under_user_temp_and_retains_sources(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    user_temp, output = tmp_path / 'user-temp', tmp_path / 'runner-work'
    user_temp.mkdir(); output.mkdir()
    calls = []
    @contextmanager
    def private(path, *, owned_root, create):
        calls.append((path, owned_root, create))
        assert path == owned_root or path.parent == owned_root
        assert owned_root.parent == user_temp
        assert create and not path.exists()
        path.mkdir()
        yield
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(user_temp))
    monkeypatch.setattr(windows_files, 'directory', private)
    state, shared, workspace = module.collection_state(output)
    root = state.parent
    assert [row[0] for row in calls] == [root, state, shared, workspace]
    assert all(row[1] == root for row in calls)
    assert not (output / 'shared').exists()
    receipt = json.loads((output / 'private-state.json').read_text())
    assert receipt['root'] == str(root) and receipt['owner'] == 'consumer-build-collection'
    # The returned source cache remains alive for the following materializer.
    (shared / 'source-checkout').mkdir()
    assert (shared / 'source-checkout').exists()


def test_windows_collection_refuses_linked_temp_before_private_creation(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    actual, alias, output = tmp_path / 'actual', tmp_path / 'alias', tmp_path / 'output'
    actual.mkdir(); output.mkdir(); alias.symlink_to(actual, target_is_directory=True)
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(alias))
    monkeypatch.setattr(windows_files, 'directory', lambda *a, **k: pytest.fail('Linked TEMP must be rejected before creation'))
    with pytest.raises(ValueError, match='reparse'):
        module.collection_state(output)
    assert not list(actual.iterdir())


def test_windows_collection_does_not_fallback_or_repair_if_private_owner_refuses(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    user_temp, output = tmp_path / 'user-temp', tmp_path / 'output'
    user_temp.mkdir(); output.mkdir()
    @contextmanager
    def refused(*args, **kwargs):
        raise PermissionError('Untrusted ancestor')
        yield
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(user_temp))
    monkeypatch.setattr(windows_files, 'directory', refused)
    with pytest.raises(PermissionError, match='Untrusted ancestor'):
        module.collection_state(output)
    assert not list(output.iterdir()) and not list(user_temp.iterdir())


def test_posix_collection_keeps_existing_output_layout(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    monkeypatch.setattr(module.sys, 'platform', 'linux')
    assert module.collection_state(tmp_path) == tuple(tmp_path / name for name in ('state', 'shared', 'workspace'))
    assert not (tmp_path / 'private-state.json').exists()
