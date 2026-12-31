import json
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
from amplifier_web import application_generations as generations
from amplifier_web.app_component_graph import normalized, digest


@pytest.mark.skipif(os.name == 'nt', reason='POSIX pointer metadata')
def test_restored_binding_first_read_and_replace_allow_access_time_update(tmp_path):
    home = tmp_path / 'app'
    pointer = home / 'updates/application-active.json'
    pointer.parent.mkdir(parents=True, mode=0o700)
    pointer.write_bytes(b'original pointer')
    pointer.chmod(0o600)
    os.utime(pointer, ns=(1, pointer.stat().st_mtime_ns))

    assert generations.binding_bytes(home) == b'original pointer'
    os.utime(pointer, ns=(1, pointer.stat().st_mtime_ns))
    assert generations.replace_binding(home, b'original pointer', b'replacement')
    assert generations.binding_bytes(home) == b'replacement'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX pointer metadata')
@pytest.mark.parametrize('changed', ['st_ino', 'st_mode', 'st_nlink', 'st_uid',
                                     'st_size', 'st_mtime_ns', 'st_ctime_ns'])
def test_binding_still_refuses_mutation_during_read(tmp_path, monkeypatch, changed):
    home = tmp_path / 'app'
    pointer = home / 'updates/application-active.json'
    pointer.parent.mkdir(parents=True, mode=0o700)
    pointer.write_bytes(b'original pointer')
    pointer.chmod(0o600)
    inode = pointer.stat().st_ino
    original = os.fstat
    reads = 0

    def changed_stat(fd):
        nonlocal reads
        info = original(fd)
        if info.st_ino != inode:
            return info
        reads += 1
        if reads == 2:
            values = {name: getattr(info, name) for name in (
                'st_dev', 'st_ino', 'st_mode', 'st_nlink', 'st_uid', 'st_gid',
                'st_size', 'st_mtime_ns', 'st_ctime_ns')}
            values[changed] += 1
            return SimpleNamespace(**values)
        return info

    monkeypatch.setattr(generations.os, 'fstat', changed_stat)
    with pytest.raises(generations.BindingChanged, match='changed while it was read'):
        generations.binding_bytes(home)
    assert pointer.read_bytes() == b'original pointer'


@pytest.fixture
def qualified(tmp_path):
    home = tmp_path / 'app'
    bootstrap = tmp_path / 'tools/amplifier-unified'
    dist = bootstrap / 'lib/python3.13/site-packages/amplifier_unified-0.1.0.dist-info'
    dist.mkdir(parents=True)
    (dist / 'METADATA').write_text('Name: amplifier-unified\nVersion: 0.1.0\n')
    graph = normalized([{'name': 'amplifier-unified', 'version': '99.0.0', 'direct': None}])
    receipt = {'revision': 'a' * 40, 'generation': 'b' * 32, 'version': '99.0.0', 'componentDigest': digest(graph)}
    folder = generations.directory(home, receipt['revision'], receipt['generation'])
    folder.mkdir(parents=True)
    (folder / 'validated.json').write_text(json.dumps(receipt))
    target = generations.promote(home, receipt, bootstrap)
    return home, bootstrap, dist, target, graph


@pytest.mark.parametrize('inherited_guard', [None, 'earlier-generation'])
@pytest.mark.parametrize('arguments', [
    ['--port', '8999'],
    ['open', '--native-json', '--next', '/?chat=kept-chat#message-7'],
])
def test_qualified_launch_preserves_arguments_and_data_scope(qualified, monkeypatch, inherited_guard, arguments):
    home, bootstrap, dist, target, graph = qualified
    monkeypatch.setattr(generations.sys, 'prefix', str(bootstrap))
    monkeypatch.setattr(generations, '__file__', str(bootstrap / 'lib/application_generations.py'))
    monkeypatch.delenv('AMPLIFIER_APP_GENERATION_EXEC', raising=False)
    if inherited_guard:
        monkeypatch.setenv('AMPLIFIER_APP_GENERATION_EXEC', inherited_guard)
    monkeypatch.setattr('subprocess.run', lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(graph)))
    calls = []
    monkeypatch.setattr(generations.os, 'execv', lambda python, args: calls.append((python, args)))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    generations.delegate(['--data-dir', str(home), *arguments])
    assert len(calls) == 1
    assert calls[0][1][-len(arguments):] == arguments
    assert generations.os.environ['AMPLIFIER_WEB_HOME'] == str(home)
    assert generations.os.environ['AMPLIFIER_APP_GENERATION_EXEC'] == target['generation']
    monkeypatch.delenv('AMPLIFIER_APP_GENERATION_EXEC')


def windows_hand_over(monkeypatch, *, console=True, status=0, entry_arguments=("open",)):
    """`hand_over` as on Windows, with stand-ins for the console, the handles and the process."""
    import signal
    import subprocess
    started, ignored = [], []

    class Child:
        def __init__(self, command, **options):
            started.append((command, options, list(ignored)))

        def wait(self):
            return status
    monkeypatch.setattr(generations.os, "name", "nt")
    monkeypatch.setattr(generations.os, "execv", lambda *args: pytest.fail("Windows has no exec."))
    monkeypatch.setattr(generations, "_console", lambda: console)
    monkeypatch.setattr(generations, "_standard", lambda descriptor: f"own handle {descriptor}")
    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    monkeypatch.setattr(signal, "signal", lambda number, action: ignored.append((number, action)))
    arguments = ["-I", "-m", "amplifier_web", "--data-dir", "C:\\Users\\Jane Doe\\app", "", 'say "hello"', *entry_arguments]
    with pytest.raises(SystemExit) as ended:
        generations.hand_over("C:\\Users\\Jane Doe\\python.exe", arguments)
    (command, options, ignored_at_start), = started
    # Each argument whole, as a list: subprocess quotes it for Windows. A
    # folder name with a space (a user name such as "Jane Doe") stays one argument.
    assert command == ["C:\\Users\\Jane Doe\\python.exe", *arguments]
    # Ctrl+C and Ctrl+Break are the child's to decide, from before it starts.
    assert ignored_at_start == [(signal.SIGINT, signal.SIG_IGN), (21, signal.SIG_IGN)]
    return ended.value.code, options


@pytest.mark.parametrize("status,ends_with", [(0, 0), (1, 1), (3, 3), (0xC000013A, 0xC000013A - (1 << 32))])
@pytest.mark.parametrize("entry_arguments", [
    ["open"], ["open", "--native-json", "--next", "/?chat=kept-chat#message-7"],
])
def test_windows_hand_over_waits_and_ends_with_the_status_of_the_app(monkeypatch, status, ends_with, entry_arguments):
    code, options = windows_hand_over(monkeypatch, status=status, entry_arguments=entry_arguments)
    assert code == ends_with
    assert code & 0xFFFFFFFF == status  # The same 32 bits reach the caller.
    assert options == {"stdin": "own handle 0", "stdout": "own handle 1", "stderr": "own handle 2",
                       "creationflags": 0}  # The app shares this process's handles and its console.


def test_windows_hand_over_from_a_process_without_a_console_opens_no_console_window(monkeypatch):
    _, options = windows_hand_over(monkeypatch, console=False)
    assert options["creationflags"] == 0x08000000  # CREATE_NO_WINDOW


def test_hand_over_is_exec_where_exec_exists(monkeypatch):
    calls = []
    monkeypatch.setattr(generations.os, "name", "posix")
    monkeypatch.setattr(generations.os, "execv", lambda python, arguments: calls.append((python, arguments)))
    generations.hand_over("/opt/app/bin/python", ["-I", "-m", "amplifier_web", "--data-dir", "/home/jane doe/app"])
    assert calls == [("/opt/app/bin/python",
                      ["/opt/app/bin/python", "-I", "-m", "amplifier_web", "--data-dir", "/home/jane doe/app"])]


def test_manual_reinstall_and_development_launch_take_precedence(qualified, monkeypatch):
    home, bootstrap, dist, target, graph = qualified
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.delenv('AMPLIFIER_APP_GENERATION_EXEC', raising=False)
    calls = []
    monkeypatch.setattr(generations.os, 'execv', lambda *args: calls.append(args))
    monkeypatch.setattr(generations.sys, 'prefix', str(bootstrap))
    # A developer importing from another checkout is never redirected.
    generations.delegate([])
    assert not calls
    monkeypatch.setattr(generations, '__file__', str(bootstrap / 'lib/application_generations.py'))
    (dist / 'direct_url.json').write_text(json.dumps({'url': 'https://example.invalid/updated'}))
    generations.delegate([])
    assert not calls
    assert generations.active(home)['generation'] == target['generation']


def test_changed_qualification_receipt_is_not_a_launch_target(qualified):
    home, bootstrap, dist, target, graph = qualified
    data = json.loads((target['folder'] / 'validated.json').read_text())
    data['componentDigest'] = 'changed'
    (target['folder'] / 'validated.json').write_text(json.dumps(data))
    with pytest.raises(ValueError, match='qualification'):
        generations.active(home)


def test_windows_compact_directory_retains_full_receipt_identity_and_old_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(generations, "sys", SimpleNamespace(platform="win32"))
    home, revision, generation = tmp_path / "app", "a" * 40, "b" * 32
    compact = generations.directory(home, revision, generation)
    assert compact == home / "updates/a" / generation
    legacy = home / "updates/applications" / revision / generation
    legacy.mkdir(parents=True)
    (legacy / "retained-evidence").write_bytes(b"unchanged")
    assert generations.directory(home, revision, generation) == legacy
    compact.mkdir(parents=True)
    with pytest.raises(ValueError, match="Ambiguous"):
        generations.directory(home, revision, generation)
    assert (legacy / "retained-evidence").read_bytes() == b"unchanged"
    assert compact.is_dir()  # Refusal never normalizes, moves or removes either.


def test_windows_short_folder_does_not_relax_revision_binding(qualified, monkeypatch):
    home, bootstrap, _, target, _ = qualified
    monkeypatch.setattr(generations, "sys", SimpleNamespace(platform="win32"))
    assert generations.active(home) == target  # Exact older retained receipt.
    receipt = json.loads((target["folder"] / "validated.json").read_text())
    receipt["generation"] = "c" * 32
    folder = generations.directory(home, receipt["revision"], receipt["generation"])
    folder.mkdir(parents=True)
    (folder / "validated.json").write_text(json.dumps(receipt))
    new = generations.promote(home, receipt, bootstrap)
    assert new["folder"] == home / "updates/a" / receipt["generation"]
    pointer = home / "updates/application-active.json"
    actual = json.loads(pointer.read_text())
    pointer.write_text(json.dumps({**actual, "revision": "f" * 40}))
    with pytest.raises(ValueError, match="qualification"):
        generations.active(home)
    assert json.loads((folder / "validated.json").read_text()) == receipt


@pytest.mark.parametrize('generation', ['e', 'f'])
def test_successive_generations_use_same_real_bootstrap_without_copy_or_previous_slot(tmp_path, generation):
    import os
    import shutil
    import subprocess
    import venv
    home, bootstrap, first, receipt = isolated_launchers(tmp_path, archive=False)
    bootstrap_before = generations.bootstrap_identity(bootstrap)
    python = bootstrap / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    environment = {name: os.environ[name] for name in ('PATH', 'SystemRoot') if name in os.environ}
    environment['AMPLIFIER_WEB_HOME'] = str(home)
    def launched():
        return json.loads(subprocess.check_output(
            [str(python), '-I', '-m', 'amplifier_web'], env=environment, text=True))['prefix']
    generations.promote(home, receipt, bootstrap)
    assert Path(launched()).resolve() == first.resolve()
    newer = {**receipt, 'generation': generation * 32}
    folder = generations.directory(home, newer['revision'], newer['generation'])
    prefix = folder / 'tools/amplifier-unified'
    venv.EnvBuilder(with_pip=False, symlinks=os.name != 'nt').create(prefix)
    site = next(prefix.glob('lib/python*/site-packages')) if os.name != 'nt' else prefix / 'Lib/site-packages'
    original_site = next(first.glob('lib/python*/site-packages')) if os.name != 'nt' else first / 'Lib/site-packages'
    shutil.copytree(original_site, site, dirs_exist_ok=True)
    (folder / 'validated.json').write_text(json.dumps(newer))
    selected = generations.promote(home, newer, bootstrap)
    assert 'previous' not in selected
    assert Path(launched()).resolve() == prefix.resolve()
    assert generations.bootstrap_identity(bootstrap) == bootstrap_before
    assert first.is_dir()  # Cleanup, not selection, owns old referenced packages.


@pytest.mark.parametrize('previous_exists', [False, True])
def test_restore_exact_promoted_target_preserves_previous_chain(qualified, previous_exists):
    home, bootstrap, _, original, _ = qualified
    previous = original if previous_exists else None
    if not previous_exists:
        (home / 'updates/application-active.json').unlink()
    receipt = json.loads((original['folder'] / 'validated.json').read_text())
    receipt['generation'] = 'c' * 32
    folder = generations.directory(home, receipt['revision'], receipt['generation'])
    folder.mkdir(parents=True)
    (folder / 'validated.json').write_text(json.dumps(receipt))
    promoted = generations.promote(home, receipt, bootstrap, retain_previous=True)
    generations.restore(home, promoted, previous, bootstrap, expected_bootstrap=promoted['bootstrap'])
    assert generations.active(home) == previous
    assert (folder / 'validated.json').is_file()


def test_restore_cannot_overwrite_later_promoted_generation(qualified):
    home, bootstrap, _, previous, _ = qualified
    receipt = json.loads((previous['folder'] / 'validated.json').read_text())
    targets = []
    for character in ('c', 'd'):
        receipt['generation'] = character * 32
        folder = generations.directory(home, receipt['revision'], receipt['generation'])
        folder.mkdir(parents=True)
        (folder / 'validated.json').write_text(json.dumps(receipt))
        targets.append(generations.promote(home, receipt, bootstrap, retain_previous=True))
    with pytest.raises(ValueError, match='changed'):
        generations.restore(home, targets[0], previous, bootstrap, expected_bootstrap=targets[0]['bootstrap'])
    assert generations.active(home) == targets[1]


def test_pointer_writers_share_a_nonblocking_lock(qualified):
    from filelock import Timeout
    home, bootstrap, _, previous, _ = qualified
    receipt = json.loads((previous['folder'] / 'validated.json').read_text())
    with generations._pointer_lock(home):
        with pytest.raises(Timeout):
            generations.promote(home, receipt, bootstrap)
        with pytest.raises(Timeout):
            generations.restore(home, previous, None, bootstrap, expected_bootstrap=previous['bootstrap'])
    assert generations.active(home) == previous


def isolated_launchers(tmp_path, archive=False):
    import os
    import shutil
    import subprocess
    import venv
    from amplifier_web import app_component_graph, app_release_artifacts, review_mode

    home = tmp_path / 'owned-app'
    bootstrap = tmp_path / 'bootstrap'
    receipt = {'revision': 'c' * 40, 'generation': 'd' * 32, 'version': '99.0.0'}
    folder = generations.directory(home, receipt['revision'], receipt['generation'])
    candidate = folder / 'tools/amplifier-unified'
    for prefix, version in ((bootstrap, '0.1.0'), (candidate, '99.0.0')):
        venv.EnvBuilder(with_pip=False, symlinks=os.name != 'nt').create(prefix)
        site = next(prefix.glob('lib/python*/site-packages')) if os.name != 'nt' else prefix / 'Lib/site-packages'
        package = site / 'amplifier_web'
        (package / 'host').mkdir(parents=True)
        (package / '__init__.py').write_text(f'__version__ = {version!r}\n')
        (package / 'host/__init__.py').write_text('')
        (package / 'host/config.py').write_text('import os\nfrom pathlib import Path\ndef app_home(): return Path(os.environ["AMPLIFIER_WEB_HOME"])\n')
        (package / 'app_updates.py').write_text('def version_tuple(value): return tuple(int(part) for part in value.split("."))\n')
        shutil.copy2(generations.__file__, package / 'application_generations.py')
        shutil.copy2(app_component_graph.__file__, package / 'app_component_graph.py')
        shutil.copy2(app_release_artifacts.__file__, package / 'app_release_artifacts.py')
        shutil.copy2(review_mode.__file__, package / 'review_mode.py')
        (package / '__main__.py').write_text('import sys,json\nfrom .application_generations import delegate\ndelegate()\nprint(json.dumps({"prefix":sys.prefix,"args":sys.argv[1:]}))\n')
        metadata = site / f'amplifier_unified-{version}.dist-info'
        metadata.mkdir()
        (metadata / 'METADATA').write_text(f'Name: amplifier-unified\nVersion: {version}\n')
    row = {'name': 'amplifier-unified', 'version': '99.0.0', 'direct': None}
    if archive:
        artifact = {'url': app_release_artifacts.SOURCE + '/releases/download/v99.0.0/' + app_release_artifacts.filename('99.0.0'),
                    'sha256': 'e' * 64, 'path': str(folder / app_release_artifacts.filename('99.0.0'))}
        row['direct'] = {'url': Path(artifact['path']).as_uri(), 'archive_info': {}}
        row['stamp'] = {'schema': 1, 'repository': app_release_artifacts.REPOSITORY,
                        'revision': receipt['revision'], 'version': '99.0.0'}
        (metadata / 'direct_url.json').write_text(json.dumps(row['direct']))
        (package / 'release-source.json').write_text(json.dumps(row['stamp']))
        receipt.update(artifact=artifact, installation=generations.bootstrap_identity(candidate))
    receipt['componentDigest'] = digest(normalized([row], **({'artifact': receipt['artifact']} if archive else {})))
    (folder / 'validated.json').write_text(json.dumps(receipt))
    return home, bootstrap, candidate, receipt


@pytest.mark.parametrize('archive', [False, True])
def test_bootstrap_execs_qualified_interpreter_in_real_isolated_environments(tmp_path, archive):
    import os
    import subprocess

    home, bootstrap, candidate, receipt = isolated_launchers(tmp_path, archive)
    generations.promote(home, receipt, bootstrap)
    python = bootstrap / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    arguments = ['--data-dir', str(home), '--port', '8999']
    environment = {name: os.environ[name] for name in ('PATH', 'SystemRoot') if name in os.environ}
    environment['AMPLIFIER_WEB_HOME'] = str(home)
    result = subprocess.check_output([str(python), '-I', '-m', 'amplifier_web', *arguments], env=environment, text=True)
    actual = json.loads(result)
    assert Path(actual['prefix']).resolve() == candidate.resolve()
    assert actual['args'] == arguments


@pytest.mark.parametrize('previous_exists', [False, True])
def test_restored_bootstrap_executes_previous_real_isolated_interpreter(tmp_path, previous_exists):
    import os
    import subprocess

    home, bootstrap, candidate, receipt = isolated_launchers(tmp_path, archive=True)
    previous = generations.promote(home, receipt, bootstrap) if previous_exists else None
    newer = {**receipt, 'generation': 'e' * 32}
    folder = generations.directory(home, newer['revision'], newer['generation'])
    folder.mkdir(parents=True)
    (folder / 'validated.json').write_text(json.dumps(newer))
    promoted = generations.promote(home, newer, bootstrap, retain_previous=True)
    generations.restore(home, promoted, previous, bootstrap, expected_bootstrap=promoted['bootstrap'])
    python = bootstrap / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    arguments = ['--data-dir', str(home), '--port', '8999']
    environment = {name: os.environ[name] for name in ('PATH', 'SystemRoot') if name in os.environ}
    environment['AMPLIFIER_WEB_HOME'] = str(home)
    actual = json.loads(subprocess.check_output(
        [str(python), '-I', '-m', 'amplifier_web', *arguments], env=environment, text=True))
    assert Path(actual['prefix']).resolve() == (candidate if previous_exists else bootstrap).resolve()
    assert actual['args'] == arguments


@pytest.mark.parametrize('reader', ['old', 'current'])
async def test_archive_preflight_uses_actual_bootstrap_reader(tmp_path, reader):
    import os
    from amplifier_web.updates import process

    home, bootstrap, candidate, receipt = isolated_launchers(tmp_path, archive=True)
    if reader == 'old':
        module = next(bootstrap.rglob('application_generations.py'))
        module.write_text('# Historical bootstrap has no archive-aware reader.\n')
    python = candidate / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    assert await generations.can_read_candidate(process, bootstrap, python, receipt) == (reader == 'current')
    assert not (home / 'updates/application-active.json').exists()


@pytest.mark.parametrize('change', ['metadata', 'stamp', 'new-dependency'])
async def test_archive_preflight_does_not_treat_changed_candidate_as_old_bootstrap(tmp_path, change):
    import os
    from amplifier_web.updates import process

    _, bootstrap, candidate, receipt = isolated_launchers(tmp_path, archive=True)
    info = next(candidate.rglob('amplifier_unified-99.0.0.dist-info'))
    if change == 'metadata':
        path = info / 'METADATA'
        path.write_text(path.read_text() + 'Summary: changed after qualification\n')
    elif change == 'stamp':
        path = info.parent / 'amplifier_web/release-source.json'
        stamp = json.loads(path.read_text())
        path.write_text(json.dumps({**stamp, 'revision': 'f' * 40}))
    else:
        extra = info.parent / 'unexpected-1.0.dist-info'
        extra.mkdir()
        (extra / 'METADATA').write_text('Name: unexpected\nVersion: 1.0\n')
    python = candidate / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    with pytest.raises(RuntimeError):
        await generations.can_read_candidate(process, bootstrap, python, receipt)


@pytest.mark.parametrize('consumer', [False, True])
async def test_bootstrap_preflight_budget_covers_consumer_inventory_without_changing_reader(tmp_path, consumer):
    import os

    bootstrap = tmp_path / 'bootstrap'
    candidate = tmp_path / 'candidate/python'
    receipt = {'revision': 'a' * 40, 'generation': 'b' * 32, 'componentDigest': 'c' * 64}
    if consumer:
        receipt['consumerBundle'] = {'manifestSha256': 'd' * 64}
    calls = []

    async def process(*args, **kwargs):
        calls.append((args, kwargs))
        return 'compatible\n'

    python = candidate / ('python.exe' if os.name == 'nt' else 'bin/python3.13')
    assert await generations.can_read_candidate(process, bootstrap, python, receipt, home=tmp_path / 'home')
    assert len(calls) == 1
    args, options = calls[0]
    assert Path(args[0]) == bootstrap / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    assert ('-B' in args) is consumer
    if consumer:
        # Full managed inventory measured 223.072s, followed by a separately
        # bounded 30s graph. Do not budget only the graph or presume IO speedup.
        assert 2 * 223.072 + 30 <= options['timeout'] <= 480
    else:
        assert options['timeout'] == 40
    assert not (tmp_path / 'home/updates/application-active.json').exists()


@pytest.mark.parametrize('reason,readable', [
    ('Duplicate or invalid runtime source identity', False),
    ('Packaged runtime source bytes changed', None),
])
async def test_reader_before_compact_source_roots_is_unsupported_not_a_broken_candidate(tmp_path, reason, readable):
    from amplifier_web.updates import process

    _, bootstrap, candidate, receipt = isolated_launchers(tmp_path, archive=True)
    # The on-disk reader of a launcher before 0.145.31 raises this exact refusal (#3230).
    module = next(bootstrap.rglob('application_generations.py'))
    module.write_text(f'def verify_candidate(target):\n    raise ValueError({reason!r})\n')
    python = candidate / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if readable is None:
        with pytest.raises(RuntimeError):
            await generations.can_read_candidate(process, bootstrap, python, receipt)
    else:
        assert await generations.can_read_candidate(process, bootstrap, python, receipt) is readable
