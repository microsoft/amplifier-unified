"""Fresh dependency preparation must be isolated from frozen generation replay."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import runtime_environment, runtime_qualification, updates
from amplifier_web.updates import UpdateManager


@pytest.mark.parametrize('platform', ['windows', 'posix'])
@pytest.mark.parametrize('relative', ['modules/fixture', '.', 'modules/with % and \u03bb'])
def test_cache_subdirectory_uses_uri_separators(platform, relative):
    from pathlib import PurePosixPath, PureWindowsPath
    path_type = PureWindowsPath if platform == 'windows' else PurePosixPath
    root = path_type('C:/fixture/cache' if platform == 'windows' else '/fixture/cache')
    assert runtime_qualification._cache_subdirectory(root / relative, root) == relative


def test_cache_subdirectory_does_not_accept_an_external_path():
    from pathlib import PureWindowsPath
    with pytest.raises(ValueError):
        runtime_qualification._cache_subdirectory(
            PureWindowsPath('C:/outside/module'), PureWindowsPath('C:/fixture/cache'))


@pytest.mark.parametrize('authority', ['', 'localhost', 'fixture-server'])
def test_installed_graph_decodes_file_uri_with_platform_path_rules(tmp_path, monkeypatch, authority):
    """PEP 610 file URLs must not become /C:/ paths relative to a UNC cwd."""
    from urllib import request
    source = tmp_path / 'source with % and \u03bb'
    source.mkdir()
    project = tmp_path / 'project'
    metadata = project / '.venv/Lib/site-packages/fixture-1.0.dist-info'
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: fixture\nVersion: 1.0\n')
    reference = source.as_uri()
    if authority:
        reference = reference.replace('file:///', 'file://' + authority + '/', 1)
    (metadata / 'direct_url.json').write_text(json.dumps({'url': reference, 'dir_info': {}}))
    calls = []
    def decode(value):
        calls.append(value)
        # A controlled platform decoder lets the authority cases run without
        # contacting a remote share. The ordinary case below uses the real one.
        return str(source)
    monkeypatch.setattr(request, 'url2pathname', decode)
    graph = runtime_qualification.installed_graph(project)
    assert len(graph) == 1 and graph[0]['path'] == str(source.resolve())
    parsed = runtime_qualification.urlsplit(reference)
    prefix = '//' + authority if authority and authority != 'localhost' else ''
    assert calls == [prefix + parsed.path]
    assert graph[0]['directUrl']['url'] == reference


@pytest.mark.parametrize('authority', ['', 'localhost', 'LOCALHOST', 'LocalHost'])
def test_installed_graph_real_file_uri_preserves_absolute_path(tmp_path, authority):
    source = tmp_path / 'source with % and \u03bb'
    source.mkdir()
    project = tmp_path / 'project'
    metadata = project / '.venv/Lib/site-packages/fixture-1.0.dist-info'
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: fixture\nVersion: 1.0\n')
    reference = source.as_uri()
    if authority:
        reference = reference.replace('file:///', 'file://' + authority + '/', 1)
    (metadata / 'direct_url.json').write_text(json.dumps({'url': reference, 'dir_info': {}}))
    graph = runtime_qualification.installed_graph(project)
    assert graph[0]['path'] == str(source.resolve())
    assert graph[0]['directUrl']['url'] == reference


def test_installed_root_matches_git_for_divergent_detached_and_changed_checkouts(tmp_path):
    import hashlib
    import subprocess

    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Fixture',
            '-c', 'user.email=test@example.invalid', *args], cwd=tmp_path)

    def verify():
        index = tmp_path / '.git/index'
        before = (index.stat().st_mtime_ns, index.read_bytes())
        old_revision = git('rev-parse', 'HEAD').decode().strip()
        old_dirty = bool(git('--no-optional-locks', 'status', '--porcelain', '--untracked-files=no'))
        witness = runtime_qualification._installed_root(tmp_path, None)
        assert witness['revision'] == old_revision
        assert witness['dirty'] == old_dirty
        assert (index.stat().st_mtime_ns, index.read_bytes()) == before
        return witness

    git('init')
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'git_url': 'test'}))
    header_name = '# branch.oid ' + 'a' * 40
    (tmp_path / header_name).write_bytes(b'one\n')
    git('add', '--', header_name)
    git('commit', '-m', 'fixture')
    git('checkout', '-b', 'upstream-peer')
    git('commit', '--allow-empty', '-m', 'upstream ahead')
    git('checkout', '-b', 'local-peer', 'HEAD~')
    git('commit', '--allow-empty', '-m', 'local ahead')
    git('branch', '--set-upstream-to=upstream-peer')
    assert git('rev-list', '--left-right', '--count', 'HEAD...@{upstream}').split() == [b'1', b'1']
    assert verify()['dirty'] is False
    git('checkout', '--detach', 'HEAD')
    (tmp_path / 'untracked').write_bytes(b'untracked')
    clean = verify()
    assert clean['dirty'] is False
    assert clean['trackedContentSha256'] == hashlib.sha256(header_name.encode() + b'\0one\n').hexdigest()

    git('mv', '--', header_name, 'renamed')
    renamed = verify()
    assert renamed['revision'] == clean['revision'] and renamed['dirty'] is True
    assert renamed['trackedContentSha256'] == hashlib.sha256(b'renamed\0one\n').hexdigest()
    (tmp_path / 'renamed').write_bytes(b'two\n')
    git('add', '--', 'renamed')
    updated = verify()
    assert updated['dirty'] is True
    assert updated['trackedContentSha256'] == hashlib.sha256(b'renamed\0two\n').hexdigest()


def test_installed_root_refuses_unborn_head(tmp_path):
    import subprocess
    subprocess.run(['git', 'init'], cwd=tmp_path, check=True)
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'git_url': 'test'}))
    with pytest.raises(ValueError, match='HEAD commit'):
        runtime_qualification._installed_root(tmp_path, None)


@pytest.mark.parametrize('oid', [b'a' * 39, b'a' * 41, b'g' * 40, b'0' * 40, b'a' * 65])
def test_installed_status_refuses_malformed_object_id(monkeypatch, oid):
    monkeypatch.setattr(runtime_qualification.subprocess, 'check_output',
                        lambda *a, **kw: b'# branch.oid ' + oid + b'\0')
    with pytest.raises(ValueError, match='HEAD commit'):
        runtime_qualification._installed_checkout_status(Path('.'), None)


def test_installed_status_accepts_sha256_without_optional_upstream_count_on_old_git(monkeypatch):
    import subprocess
    commands = []
    def output(command, **kwargs):
        commands.append(command)
        if '--no-ahead-behind' in command:
            raise subprocess.CalledProcessError(129, command)
        return b'# branch.oid ' + b'b' * 64 + b'\0# branch.head main\0'
    monkeypatch.setattr(runtime_qualification.subprocess, 'check_output', output)
    assert runtime_qualification._installed_checkout_status(Path('.'), None) == ('b' * 64, False)
    assert commands[0] == [*commands[1], '--no-ahead-behind']


def _root_distribution(project, name, source=None):
    metadata = project / '.venv/Lib/site-packages' / (name + '-1.0.dist-info')
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n')
    if source is not None:
        (metadata / 'direct_url.json').write_text(json.dumps({'url': source.as_uri(), 'dir_info': {}}))
    return runtime_qualification.importlib.metadata.PathDistribution(metadata)


def test_installed_roots_keep_aliases_graph_order_and_fresh_content(tmp_path, monkeypatch):
    import hashlib
    import subprocess
    project = tmp_path / 'project'
    roots, expected = [], {}
    for name in ('one', 'two'):
        root = tmp_path / name
        root.mkdir()
        (root / 'module').mkdir()
        content = ('source ' + name + '\n').encode()
        (root / 'tracked.txt').write_bytes(content)
        def git(*args):
            return subprocess.check_output(['git', '-c', 'user.name=Fixture',
                '-c', 'user.email=fixture@example.invalid', *args], cwd=root, text=True).strip()
        git('init')
        git('add', 'tracked.txt')
        git('commit', '-m', 'fixture')
        revision = git('rev-parse', 'HEAD')
        url = 'https://example.invalid/' + name
        (root / '.amplifier_cache_meta.json').write_text(json.dumps({'git_url': url, 'ref': 'main'}))
        expected[root] = {'url': url, 'ref': 'main', 'revision': revision, 'dirty': False,
            'trackedContentSha256': hashlib.sha256(b'tracked.txt\0' + content).hexdigest()}
        roots.append(root)
    entries = [('zeta', roots[0]), ('beta', roots[1]), ('alias', roots[0] / 'module'), ('plain', None)]
    distributions = [_root_distribution(project, name, source) for name, source in entries]
    monkeypatch.setattr(runtime_qualification.importlib.metadata, 'distributions', lambda **kw: distributions)
    original = runtime_qualification._installed_root
    reads, observed = [], {}
    def read(root, env):
        reads.append(root)
        value = original(root, env)
        observed[root] = value
        return value
    monkeypatch.setattr(runtime_qualification, '_installed_root', read)
    graph = runtime_qualification.installed_graph(project)
    oracle = []
    for name, source in entries:
        row = {'name': name, 'version': '1.0'}
        if source is not None:
            root = roots[0] if name in {'zeta', 'alias'} else roots[1]
            row.update(path=str(source), directUrl={'url': source.as_uri(), 'dir_info': {}},
                cacheSource={**expected[root], 'subdirectory': 'module' if name == 'alias' else '.'})
        oracle.append(row)
    assert graph == sorted(oracle, key=lambda row: row['name'])
    assert sorted(reads) == sorted(roots)  # Two package paths share one physical root.
    (roots[0] / 'tracked.txt').write_bytes(b'source NEW\n')
    with pytest.raises(ValueError, match='changed after qualification'):
        runtime_qualification.verify_recorded(project, tmp_path, expected=graph)
    assert all(reads.count(root) == 2 for root in roots)
    assert observed[roots[0]]['dirty'] is True
    assert observed[roots[0]]['trackedContentSha256'] != expected[roots[0]]['trackedContentSha256']


@pytest.mark.parametrize('root_fails', [False, True])
def test_installed_roots_preserve_error_before_later_distribution(tmp_path, monkeypatch, root_fails):
    root = tmp_path / 'root'
    (root / '.git').mkdir(parents=True)
    (root / '.amplifier_cache_meta.json').write_text('{}')
    project = tmp_path / 'project'
    first = _root_distribution(project, 'first', root)
    broken = _root_distribution(project, 'broken')
    (broken._path / 'direct_url.json').write_text('{invalid')
    monkeypatch.setattr(runtime_qualification.importlib.metadata, 'distributions', lambda **kw: [first, broken])
    def read(root, env):
        if root_fails:
            raise ValueError('earlier checkout failed')
        return {}
    monkeypatch.setattr(runtime_qualification, '_installed_root', read)
    error = ValueError if root_fails else json.JSONDecodeError
    message = 'earlier checkout failed' if root_fails else 'property name'
    with pytest.raises(error, match=message):
        runtime_qualification.installed_graph(project)


@pytest.mark.parametrize('fail', [False, True])
def test_installed_roots_bound_concurrency_and_settle_before_exit(tmp_path, monkeypatch, fail):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock, Thread
    project = tmp_path / 'project'
    roots, distributions = [], []
    for index in range(9):
        root = tmp_path / str(index)
        (root / '.git').mkdir(parents=True)
        (root / '.amplifier_cache_meta.json').write_text('{}')
        roots.append(root)
        distributions.append(_root_distribution(project, 'fixture-' + str(index), root))
    monkeypatch.setattr(runtime_qualification.importlib.metadata, 'distributions', lambda **kw: distributions)
    release, fail_now, two_started, shutting_down, done = (Event() for _ in range(5))
    lock = Lock()
    active = peak = 0
    started, finished, shutdowns, outcome = [], [], [], []
    class Readers(ThreadPoolExecutor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            shutdowns.append((wait, cancel_futures))
            shutting_down.set()
            return super().shutdown(wait=wait, cancel_futures=cancel_futures)
    def read(root, env):
        nonlocal active, peak
        with lock:
            started.append(root)
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_started.set()
        try:
            if fail and root == roots[0]:
                assert fail_now.wait(5), 'fixture did not release the failed read'
                raise ValueError('first checkout failed')
            assert release.wait(5), 'fixture did not release the root read'
            return {'revision': root.name}
        finally:
            with lock:
                active -= 1
                finished.append(root)
    def verify():
        try:
            outcome.append(runtime_qualification.installed_graph(project))
        except BaseException as error:
            outcome.append(error)
        finally:
            done.set()
    monkeypatch.setattr(runtime_qualification, 'ThreadPoolExecutor', Readers)
    monkeypatch.setattr(runtime_qualification, '_installed_root', read)
    caller = Thread(target=verify)
    caller.start()
    try:
        assert two_started.wait(5)
        assert active == peak == 2 and not done.is_set()
        if fail:
            fail_now.set()
            assert shutting_down.wait(5)
            assert not done.is_set()  # Other started reads still hold the call.
        release.set()
    finally:
        fail_now.set()
        release.set()
        caller.join(5)
    assert not caller.is_alive() and done.is_set() and active == 0
    assert sorted(started) == sorted(finished) and peak == 2
    assert shutdowns == [(True, True)]
    if fail:
        assert type(outcome[0]) is ValueError and str(outcome[0]) == 'first checkout failed'
    else:
        assert [row['name'] for row in outcome[0]] == ['fixture-' + str(i) for i in range(9)]
        assert len(started) == 9


@pytest.mark.parametrize('platform', ['win32', 'linux', 'darwin'])
def test_installed_git_metadata_policy_is_windows_only(monkeypatch, platform):
    from amplifier_web import reset
    expected = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.longpaths', 'GIT_CONFIG_VALUE_0': 'true'}
    calls = []
    monkeypatch.setattr(runtime_qualification, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(reset, 'repository_environment', lambda: calls.append(True) or expected)
    assert runtime_qualification._installed_git_environment() == (expected if platform == 'win32' else None)
    assert calls == ([True] if platform == 'win32' else [])


def _windows_eol_fixture(tmp_path, monkeypatch, *, setting='true'):
    """A real CRLF checkout plus isolated personal config, without network."""
    import os
    import subprocess
    from amplifier_web import reset
    user = tmp_path / 'user'
    user.mkdir()
    config = (
        '[core]\n autocrlf = true\n'
        '[credential]\n helper = !DO_NOT_EXECUTE\n'
        '[http]\n extraHeader = Authorization: fixture-secret\n'
        '[url "ssh://DO_NOT_USE/"]\n insteadOf = https://example.invalid/\n'
        '[include]\n path = include.gitconfig\n')
    (user / '.gitconfig').write_text(config)
    (user / 'include.gitconfig').write_text('[core]\n autocrlf = false\n')
    monkeypatch.setenv('HOME', str(user))
    monkeypatch.setenv('USERPROFILE', str(user))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(user))
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(user / '.gitconfig'))
    monkeypatch.setenv('GIT_CONFIG_SYSTEM', os.devnull)
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS', 'anonymous')
    source = tmp_path / 'cache'
    source.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-c', 'user.name=Fixture',
            '-c', 'user.email=fixture@example.invalid', *args], cwd=source).strip()
    git('init')
    tracked = source / 'tracked.txt'
    tracked.write_bytes(b'original\nsecond\n')
    (source / 'binary.dat').write_bytes(b'\x00binary\n')
    git('-c', 'core.autocrlf=false', 'add', '.')
    git('commit', '-m', 'fixture')
    tracked.write_bytes(b'original\r\nsecond\r\n')
    revision = git('rev-parse', 'HEAD').decode()
    (source / '.amplifier_cache_meta.json').write_text(json.dumps({
        'git_url': 'https://example.invalid/fixture', 'ref': 'main', 'commit': revision}))
    project = tmp_path / 'project'
    for name in ('amplifier_fixture_a', 'amplifier_fixture_b'):
        dist = project / '.venv/Lib/site-packages' / (name + '-1.0.dist-info')
        dist.mkdir(parents=True)
        (dist / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n')
        (dist / 'direct_url.json').write_text(json.dumps({'url': source.as_uri(), 'dir_info': {}}))
    (user / '.gitconfig').write_text(config.replace('autocrlf = true', 'autocrlf = ' + setting))
    isolated = reset.repository_environment(anonymous=True)
    monkeypatch.setattr(runtime_qualification, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(runtime_qualification, '_installed_git_environment', lambda: isolated)
    return source, project, isolated, git


def test_anonymous_windows_metadata_preserves_eol_without_personal_auth(tmp_path, monkeypatch):
    import hashlib
    import os
    import subprocess
    source, project, isolated, git = _windows_eol_fixture(tmp_path, monkeypatch)
    # Actual predecessor discriminator: the anonymous environment alone reports M.
    assert subprocess.check_output(['git', '--no-optional-locks', 'status',
        '--porcelain', '--untracked-files=no'], cwd=source, env=isolated).strip()
    before_env = dict(os.environ)
    before_index = hashlib.sha256((source / '.git/index').read_bytes()).hexdigest()
    before_content = (source / 'tracked.txt').read_bytes()
    original = runtime_qualification.subprocess.run
    lookups = []
    def observe(argv, **kwargs):
        if 'config' in argv:
            lookups.append(argv)
            assert argv == ['git', '--no-optional-locks', 'config', '--no-includes',
                            '--get', 'core.autocrlf']
        return original(argv, **kwargs)
    monkeypatch.setattr(runtime_qualification.subprocess, 'run', observe)
    graph = runtime_qualification.installed_graph(project)
    assert len(graph) == 2 and not any(row['cacheSource']['dirty'] for row in graph)
    assert len(lookups) == 1  # One scalar lookup per distinct checkout, not distribution.
    assert hashlib.sha256((source / '.git/index').read_bytes()).hexdigest() == before_index
    assert (source / 'tracked.txt').read_bytes() == before_content
    assert dict(os.environ) == before_env
    monkeypatch.setattr(runtime_qualification.subprocess, 'run', original)
    child = runtime_qualification._installed_checkout_environment(source, isolated)
    assert child['GIT_CONFIG_GLOBAL'] == os.devnull and child['GIT_CONFIG_SYSTEM'] == os.devnull
    pairs = {child[f'GIT_CONFIG_KEY_{i}']: child[f'GIT_CONFIG_VALUE_{i}']
             for i in range(int(child['GIT_CONFIG_COUNT']))}
    assert pairs['core.autocrlf'] == 'true'
    assert pairs['credential.helper'] == '' and pairs['http.extraHeader'] == ''
    assert not any(key.startswith(('url.', 'include.')) for key in pairs)
    assert 'core.autocrlf' not in {isolated[f'GIT_CONFIG_KEY_{i}']
                                  for i in range(int(isolated['GIT_CONFIG_COUNT']))}


def test_windows_eol_metadata_rejects_malformed_policy(tmp_path, monkeypatch):
    source, project, isolated, git = _windows_eol_fixture(tmp_path, monkeypatch, setting='unexpected')
    with pytest.raises(ValueError, match='line-ending policy'):
        runtime_qualification.installed_graph(project)


@pytest.mark.parametrize('change', [
    'none', 'text', 'binary', 'staged', 'staged-restored',
    'local-false', 'local-input', 'mode', 'deleted',
])
async def test_staged_source_policy_uses_the_same_windows_checkout_eol_policy(tmp_path, monkeypatch, change):
    import hashlib
    import os
    from amplifier_web import updates
    source, _, isolated, git = _windows_eol_fixture(tmp_path, monkeypatch)
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS', 'anonymous')
    if change == 'text':
        (source / 'tracked.txt').write_bytes(b'changed\r\nsecond\r\n')
    elif change == 'binary':
        (source / 'binary.dat').write_bytes(b'\x00binary\r\n')
    elif change in {'staged', 'staged-restored'}:
        (source / 'tracked.txt').write_bytes(b'changed\r\nsecond\r\n')
        git('-c', 'core.autocrlf=true', 'add', 'tracked.txt')
        if change == 'staged-restored':
            (source / 'tracked.txt').write_bytes(b'original\r\nsecond\r\n')
    elif change.startswith('local-'):
        git('config', '--local', 'core.autocrlf', change.removeprefix('local-'))
    elif change == 'mode':
        git('config', '--local', 'core.filemode', 'true')
        (source / 'tracked.txt').chmod(0o755)
    elif change == 'deleted':
        (source / 'tracked.txt').unlink()
    before = {p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in source.rglob('*') if p.is_file()}
    before_env = dict(os.environ)
    protected, artifacts = await updates.cache_changes(source)
    assert bool(protected) is (change not in {'none', 'local-input'})
    assert artifacts == []  # EOL interpretation is not a restorable cache artifact.
    assert {p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in source.rglob('*') if p.is_file()} == before
    assert dict(os.environ) == before_env


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
def test_checkout_eol_lookup_does_not_change_posix_policy(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(runtime_qualification, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(runtime_qualification.subprocess, 'run',
                        lambda *a, **k: pytest.fail('POSIX metadata must not read Windows EOL policy'))
    env = {'AMPLIFIER_GITHUB_ACCESS': 'anonymous'}
    assert runtime_qualification._installed_checkout_environment(tmp_path, env) is env


async def test_resume_cannot_enable_refresh(tmp_path):
    from amplifier_web.host.session import prepare_manager
    with pytest.raises(ValueError, match='new isolated qualification'):
        await prepare_manager(tmp_path, resume=True, refresh_dependencies=True)


def test_recorded_graph_rejects_later_distribution_changes(tmp_path, monkeypatch):
    row = {'name': 'amplifier-fixture', 'version': '1.0', 'directUrl': {'url': 'https://example.invalid/fixture',
        'vcs_info': {'vcs': 'git', 'requested_revision': 'main', 'commit_id': 'a' * 40}}}
    (tmp_path / 'runtime-installed.json').write_text(json.dumps([row]))
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda project: [row])
    runtime_qualification.verify_recorded(tmp_path / 'project', tmp_path)
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda project: [{**row, 'version': '2.0'}])
    with pytest.raises(ValueError, match='changed after qualification'):
        runtime_qualification.verify_recorded(tmp_path / 'project', tmp_path)


from test_host_session_resume import mounted_host


async def test_host_forwards_fresh_policy_but_ordinary_preparation_keeps_defaults(mounted_host, tmp_path):
    from amplifier_web.host.session import prepare_manager
    h = mounted_host
    overrides = tmp_path / 'qualified-overrides.txt'
    overrides.write_text('amplifier-core==1.6.1\n')
    await prepare_manager(h.config.workspace, runtime=h.runtime, resume=False,
                          refresh_dependencies=True, install_overrides=overrides)
    policy = h.loaded.prepare.call_args.kwargs
    assert policy['refresh_dependencies'] is True and policy['install_overrides'] == overrides
    h.session.execute.assert_not_called()
    h.runtime.session_id = 'ordinary-new-session'
    await prepare_manager(h.config.workspace, runtime=h.runtime, resume=False)
    policy = h.loaded.prepare.call_args.kwargs
    assert 'refresh_dependencies' not in policy and 'install_overrides' not in policy
    h.session.execute.assert_not_called()


def test_legacy_worker_generation_has_no_new_install_policy(tmp_path):
    assert runtime_qualification.active_install_overrides(tmp_path) is None
    assert not (tmp_path / 'updates').exists()


def test_active_additions_cannot_replace_any_qualified_dependency(tmp_path, monkeypatch):
    original = {'name': 'amplifier-original', 'version': '1.0'}
    added = {'name': 'amplifier-lazy', 'version': '2.0'}
    (tmp_path / 'runtime-installed.json').write_text(json.dumps([original]))
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda project: [original, added])
    runtime_qualification.verify_recorded(tmp_path, tmp_path, allow_additions=True)
    with pytest.raises(ValueError, match='changed after qualification'):
        runtime_qualification.verify_recorded(tmp_path, tmp_path)
    monkeypatch.setattr(runtime_qualification, 'installed_graph', lambda project: [{**original, 'version': '1.1'}, added])
    with pytest.raises(ValueError, match='changed after qualification'):
        runtime_qualification.verify_recorded(tmp_path, tmp_path, allow_additions=True)


def test_installer_overrides_preserve_editable_and_local_sources(tmp_path):
    (tmp_path / 'uv.lock').write_text('''version=1
[[package]]
name="amplifier-editable"
version="1.0"
source={editable="../cached-module"}
[[package]]
name="amplifier-local"
version="1.0"
source={directory="../local-module"}
''')
    output = runtime_qualification.lock_overrides(tmp_path, tmp_path / 'overrides.txt').read_text()
    assert '-e ' + (tmp_path.parent / 'cached-module').as_uri() in output
    assert 'amplifier-local @ ' + (tmp_path.parent / 'local-module').as_uri() in output


async def test_refresh_preparation_never_imports_or_mounts_live_runtime(mounted_host, monkeypatch):
    import builtins
    from amplifier_web.host.session import prepare_dependencies
    h = mounted_host
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name.startswith('amplifier_module_loop_live') or name in {
                'children', 'storage', 'amplifier_foundation.session.activation',
                'amplifier_foundation.session.transcript_guard'}:
            raise AssertionError('Refresh preparation imported a live session before its sources froze')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    monkeypatch.setattr('amplifier_web.host.session.installed_loop_source', lambda: '/qualified/loop-package')
    overrides = h.home / 'qualified-overrides.txt'
    await prepare_dependencies(h.config.workspace, bundle='anchors', install_overrides=overrides)
    h.loaded.prepare.assert_awaited_once()
    policy = h.loaded.prepare.call_args.kwargs
    assert policy['refresh_dependencies'] is True and policy['strict'] is True
    assert policy['install_overrides'] == overrides
    assert policy['cache_dir'] == h.config.registry_home / 'cache'
    assert policy['source_resolver']('loop-live', 'old-source') == '/qualified/loop-package'
    h.prepared.create_session.assert_not_awaited()
    h.session.execute.assert_not_awaited()
    assert not h.path.exists() and not h.writes


@pytest.mark.parametrize('source_kind', ['git-wheel', 'editable', 'local-wheel'])
def test_loop_mount_uses_the_exact_installed_runtime_source(tmp_path, monkeypatch, source_kind):
    import importlib.metadata
    import importlib.util
    from amplifier_web.host.session import installed_loop_source, module_source
    editable = source_kind == 'editable'
    package = tmp_path / ('src/amplifier_module_loop_live' if editable else 'amplifier_module_loop_live')
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('raise AssertionError("Do not import source while locating it")\n')
    direct = {'url': tmp_path.as_uri(), 'dir_info': {'editable': True}} if editable else {'url':'https://example.invalid/loop','vcs_info':{'vcs':'git','commit_id':'a'*40}}
    if source_kind == 'local-wheel':
        direct = {'url': (tmp_path / 'local-build-source').as_uri(), 'dir_info': {}}
    distribution = SimpleNamespace(read_text=lambda _: json.dumps(direct), locate_file=lambda path: tmp_path / path)
    monkeypatch.setattr(importlib.metadata, 'distribution', lambda name: distribution)
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name: SimpleNamespace(origin=str(package / '__init__.py')))
    assert installed_loop_source() == str(package)
    assert module_source(SimpleNamespace(module_sources={}), False, 'loop-live', 'git+https://example.invalid/second-copy') == str(package)
    # Matching version/revision is not enough to excuse a second import tree.
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name: SimpleNamespace(origin=str(tmp_path / 'other-copy/__init__.py')))
    with pytest.raises(ValueError, match='does not match its installed distribution'):
        installed_loop_source()


def test_package_payload_verification_keeps_content_and_symlink_boundaries(tmp_path):
    from amplifier_web.runtime_qualification import package_content
    root=tmp_path/'.venv/lib/python3.13/site-packages';root.mkdir(parents=True)
    metadata=root/'fixture-1.dist-info';metadata.mkdir()
    (metadata/'METADATA').write_text('Metadata-Version: 2.1\nName: fixture\nVersion: 1\n')
    payload=root/'fixture';payload.mkdir()
    (payload/'code.py').write_text('version=1')
    outside=tmp_path/'outside';outside.mkdir()
    (outside/'ignored.py').write_text('external=1')
    (payload/'external').symlink_to(outside,target_is_directory=True)
    (metadata/'RECORD').write_text('fixture/code.py,,\nfixture/external/ignored.py,,\n')
    first=package_content(tmp_path)
    (outside/'ignored.py').write_text('external=2')
    assert package_content(tmp_path)==first
    (payload/'code.py').write_text('version=2')
    assert package_content(tmp_path)!=first


def test_package_payload_ignores_only_uv_distribution_cache_bookkeeping(tmp_path):
    from amplifier_web.runtime_qualification import package_content
    root = tmp_path / '.venv/lib/python3.13/site-packages'
    metadata = root / 'fixture-1.dist-info'
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: fixture\nVersion: 1\n')
    package = root / 'fixture'
    package.mkdir()
    (package / 'code.py').write_text('VALUE = 1\n')
    (package / 'uv_cache.json').write_text('{"package_owned":1}')
    (metadata / 'uv_cache.json').write_text('{"timestamp":1}')
    (metadata / 'RECORD').write_text(
        'fixture/code.py,,\nfixture/uv_cache.json,,\nfixture-1.dist-info/uv_cache.json,,\n')
    original = package_content(tmp_path)
    (metadata / 'uv_cache.json').write_text('{"timestamp":2}')
    assert package_content(tmp_path) == original
    (package / 'uv_cache.json').write_text('{"package_owned":2}')
    assert package_content(tmp_path) != original
    (package / 'uv_cache.json').write_text('{"package_owned":1}')
    (package / 'code.py').write_text('VALUE = 2\n')
    assert package_content(tmp_path) != original
