"""Retained workspace setup receipts. Git imports never run under the app lock."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import selectors
import sys
import time
import uuid

from filelock import FileLock
from filelock import Timeout as LockTimeout
from amplifier_worktrees.git import atomic
from .workspace_placement import _validate_created_directory
from .bundle_defaults import automatic_starter

GIT_TIMEOUT_SECONDS = 180
GIT_STDOUT_LIMIT = 65536
GIT_STDERR_LIMIT = 1048576
_WORKSPACE_GIT_EXCLUDE = (
    '# Workspace notes only; projects retain independent Git history.\n'
    '# Exclude all child folders (including future repositories).\n'
    '/*/\n'
    '*.env\n.env*\nkeys.env\n*.key\n*.pem\n*.p12\n*.pfx\n'
    '*.log\n*.tmp\n.DS_Store\n'
)
_FCHDIR_EXEC = (
    'import os,sys\n'
    'try:\n'
    ' fd=int(sys.argv[1]);os.fchdir(fd);os.close(fd);os.execvp(sys.argv[2],sys.argv[2:])\n'
    'except BaseException as e:\n'
    ' try:sys.stderr.write(f"{e}\\n");sys.stderr.flush()\n'
    ' except BaseException:pass\n'
    ' os._exit(127)\n'
)


def _uses_proc_self_fd():
    return Path('/proc/self/fd').is_dir()


def _record_file(value, path, status):
    if not any(item.get('path') == path for item in value['files']):
        value['files'].append({'path': path, 'status': status})


def receipt_path(home, identity):
    uuid.UUID(identity)
    return home / 'workspace-setup' / (identity + '.json')


def inspect(home, identity):
    try:
        return json.loads(receipt_path(home, identity).read_text())
    except FileNotFoundError:
        raise ValueError('No starter setup receipt exists for this workspace.') from None


def recover(home, identity):
    """Observe durable receipts after restart; never replay Git or scaffold work."""
    target = receipt_path(home, identity)
    try:
        with FileLock(str(target) + '.lock', timeout=0):
            value = inspect(home, identity)
            if value['status'] in {'pending', 'running'}:
                if value.get('rootGit', {}).get('status') == 'running':
                    value['rootGit']['status'] = 'unknown'
                for row in value['repositories']:
                    if row['status'] == 'running':
                        row.update(status='unknown', error='Import interrupted. Inspect retained work before retrying.')
                value.update(status='interrupted', error='Setup was interrupted. No operations were replayed.',
                             revision=value['revision'] + 1)
                atomic(target, value)
            _release_default(home, value, target)
            return value
    except LockTimeout:
        return inspect(home, identity)  # Another live owner holds its setup lease.


def initialize(home, placement):
    identity = placement['planId']
    target = receipt_path(home, identity)
    target.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(target) + '.lock'):
        if target.exists():
            return inspect(home, identity)
        starter = placement.get('starter')
        if not starter:
            return None
        rows = [{**row, 'status': 'pending'} for row in starter['repositories']]
        value = {'id': identity, 'revision': 1, 'path': placement['path'],
                 'directoryIdentity': placement['directoryIdentity'], 'starter': starter,
                 'status': 'pending', 'files': [], 'repositories': rows, 'error': None}
        atomic(target, value)
        return value


def retry(home, identity, revision):
    target = receipt_path(home, identity)
    with FileLock(str(target) + '.lock', timeout=0):
        value = inspect(home, identity)
        _validate_created_directory(value)
        if value['revision'] != revision:
            raise ValueError('Workspace setup changed. Inspect its latest receipt before retrying.')
        if value['status'] == 'ready':
            return value
        if value.get('rootGit', {}).get('status') in {'running', 'unknown'}:
            raise ValueError('Workspace Git initialization was interrupted. Preserve and inspect its metadata; it was not replayed.')
        # Explicit retry admits only unfinished steps. Completed imports are
        # never fetched/merged/reset. Unknown clone outcomes require inspection.
        if any(row['status'] in {'running', 'unknown'} for row in value['repositories']):
            raise ValueError('An import was interrupted. Inspect its retained folder; it was not replayed.')
        value.update(status='pending', error=None, revision=value['revision'] + 1)
        atomic(target, value)
        return value


def _child_fd(root, name):
    try:
        os.mkdir(name, dir_fd=root)
    except FileExistsError:
        pass
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)


def _write_new(root, directory, filename, content):
    fd = _child_fd(root, directory) if directory else os.dup(root)
    temporary = '.starter-' + uuid.uuid4().hex
    try:
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(out, 'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, filename, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        except FileExistsError:
            return 'preserved'
        return 'created'
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)


def _release_default(home, value, target):
    """Convert only an unchanged, proven host-generated legacy starter setting.

    Setup/placement receipts remain historical evidence; no conversation or
    custom definition is migrated. Foreign or edited files remain explicit.
    """
    starter = value.get('starter', {})
    if (os.name != 'posix' or not value.get('scaffolded') or not automatic_starter(starter)
            or starter.get('bundleDefault') == 'release' or value.get('bundleDefaultMigration')):
        return
    try:
        placement = json.loads((home / 'workspace-placement' / (value['id'] + '.json')).read_text())
        if (not isinstance(placement, dict)
                or placement.get('starter') != starter or placement.get('path') != value['path']
                or placement.get('planId') != value['id'] or not placement.get('attempt')):
            return
        attempt = placement['attempt']
        if Path(attempt).name != attempt or not attempt.startswith('receipt-'):
            return
        created = json.loads((home / 'workspace-placement' / attempt).read_text())
        if (not isinstance(created, dict)
                or created.get('outcome') != 'created' or created.get('starter') != starter
                or created.get('planId') != value['id'] or created.get('path') != value['path']
                or created.get('directoryIdentity') != value['directoryIdentity']):
            return
        _validate_created_directory(value)
        root = os.open(value['path'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            opened = os.fstat(root)
            if [opened.st_dev, opened.st_ino] != value['directoryIdentity']:
                return
            directory = os.open('.amplifier', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
            try:
                import yaml
                replacement = yaml.safe_dump({'bundle': {'releaseDefault': starter['id']}})
                if starter.get('bundle'):
                    if {'path': '.amplifier/settings.yaml', 'status': 'created'} not in value['files']:
                        return
                    expected = yaml.safe_dump({'bundle': {'active': starter['bundle']}}).encode()
                    fd = os.open('settings.yaml', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
                    with os.fdopen(fd, 'rb') as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or stream.read(len(expected) + 1) != expected:
                            return
                    # Share the normal settings writer's lease. Recheck the
                    # inode and exact bytes under that lease before replacement.
                    path = Path(value['path']) / '.amplifier/settings.yaml'
                    with FileLock(str(path) + '.lock', timeout=0):
                        fd = os.open('settings.yaml', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
                        with os.fdopen(fd, 'rb') as stream:
                            current = os.fstat(stream.fileno())
                            if (not stat.S_ISREG(current.st_mode)
                                    or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                                    or stream.read(len(expected) + 1) != expected):
                                return
                        temporary = '.starter-' + uuid.uuid4().hex
                        try:
                            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                         0o600, dir_fd=directory)
                            with os.fdopen(fd, 'w') as stream:
                                stream.write(replacement)
                                stream.flush()
                                os.fsync(stream.fileno())
                            os.replace(temporary, 'settings.yaml', src_dir_fd=directory, dst_dir_fd=directory)
                        finally:
                            try:
                                os.unlink(temporary, dir_fd=directory)
                            except FileNotFoundError:
                                pass
                else:
                    if _write_new(root, '.amplifier', 'settings.yaml', replacement) != 'created':
                        return
            finally:
                os.close(directory)
        finally:
            os.close(root)
        value['bundleDefaultMigration'] = {'policy': 'release', 'starterId': starter['id']}
        value['revision'] += 1
        atomic(target, value)
    except (OSError, ValueError, KeyError, TypeError, LockTimeout):
        # Missing/ambiguous provenance is not permission to rewrite a setting.
        return


def _raw_git(fd, *args, overrides=(), allow_missing=False, failure_message=None, _anonymous=False, _timeout=None):
    # The child inherits the pinned directory descriptor, so replacing a path
    # or ancestor cannot redirect Git into a borrowed checkout. No shell or
    # repo hooks. On POSIX hosts without /proc/self/fd (such as macOS, where
    # /dev/fd/<fd> is devfs and cannot be used as cwd), a fresh child
    # interpreter calls os.fchdir(fd) + os.execvp so no Python preexec_fn runs
    # after fork() in a multithreaded host.
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_SSH_COMMAND': 'ssh -oBatchMode=yes -oStrictHostKeyChecking=yes'}
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR',
                 'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES'):
        env.pop(name, None)  # A caller's checkout cannot redirect the pinned cwd.
    from .reset import repository_environment, anonymous_retry_environment
    if _anonymous or env.get('AMPLIFIER_GITHUB_ACCESS') == 'anonymous':
        env = repository_environment(env, anonymous=True)
    command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
               '-c', 'protocol.file.allow=never', *overrides, *args]
    if _uses_proc_self_fd():
        popen_args, popen_cwd = command, f'/proc/self/fd/{fd}'
    else:
        popen_args = [sys.executable, '-B', '-I', '-S', '-c', _FCHDIR_EXEC, str(fd), *command]
        popen_cwd = None
    process = subprocess.Popen(popen_args, cwd=popen_cwd, pass_fds=(fd,), env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    output, error_output = bytearray(), bytearray()
    totals = {'stdout': 0, 'stderr': 0}
    settled = False
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, 'stdout')
        streams.register(process.stderr, selectors.EVENT_READ, 'stderr')
        deadline = time.monotonic() + (_timeout if _timeout is not None else GIT_TIMEOUT_SECONDS)
        try:
            while streams.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError(f'Repository access timed out after {GIT_TIMEOUT_SECONDS:g} seconds. Check access before retrying.')
                for key, _ in streams.select(min(.05, remaining)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        streams.unregister(key.fileobj)
                        continue
                    totals[key.data] += len(chunk)
                    limit = GIT_STDOUT_LIMIT if key.data == 'stdout' else GIT_STDERR_LIMIT
                    if totals[key.data] > limit:
                        raise ValueError('Repository output exceeds the setup limit. Retained files were not removed.')
                    if key.data == 'stdout':
                        output.extend(chunk)
                    else:
                        error_output.extend(chunk)
            try:
                process.wait(timeout=max(.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise ValueError(f'Repository access timed out after {GIT_TIMEOUT_SECONDS:g} seconds. Check access before retrying.') from None
            settled = True
        finally:
            # Reap the whole process group on all exits, including output limit
            # or an unexpected decoding/read failure; no disk spool can grow.
            if not settled or process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            process.stdout.close()
            process.stderr.close()
        if process.returncode == 127:
            raise ValueError('Git could not be started in the workspace folder. Verify that Git is installed and accessible before retrying.')
        if process.returncode and not (allow_missing and process.returncode == 1):
            retry = anonymous_retry_environment(('git', *args), env, bytes(output), bytes(error_output))
            remaining = deadline - time.monotonic()
            if retry is not None and remaining > 0:
                return _raw_git(fd, *args, overrides=overrides, allow_missing=allow_missing,
                                failure_message=failure_message, _anonymous=True, _timeout=remaining)
            raise ValueError(failure_message or 'Repository access failed. Check its source, branch and Git credentials before retrying.')
        return output.decode().strip()


def _git(fd, *args):
    # Match managed-worktree hardening while keeping a pinned cwd descriptor.
    keys = _raw_git(fd, 'config', '--null', '--name-only', '--get-regexp',
                    r'^filter\..*\.(clean|smudge|process|required)$', allow_missing=True)
    drivers = {key.rsplit('.', 1)[0] for key in keys.split('\0') if key}
    overrides = []
    for driver in sorted(drivers):
        for suffix, value in (('clean', ''), ('smudge', ''), ('process', ''), ('required', 'false')):
            overrides.extend(('-c', driver + '.' + suffix + '=' + value))
    return _raw_git(fd, *args, overrides=overrides)


def _read_regular_file(parent_fd, name, *, limit=1048576):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'{name} is not a regular file.')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f'{name} exceeds the setup inspection limit.')
        return data


def _verify_workspace_git(root, metadata, value, *, require_config=False):
    """Verify pinned workspace Git metadata and effective exclusion rules."""
    expected_identity = value.get('rootGit', {}).get('directoryIdentity')
    current = os.stat('.git', dir_fd=root, follow_symlinks=False)
    if [current.st_dev, current.st_ino] != expected_identity:
        raise ValueError('Workspace Git location changed. Preserve and inspect the retained metadata.')
    if require_config:
        if _raw_git(
            metadata, '--git-dir=.', 'rev-parse', '--resolve-git-dir', '.',
            failure_message='Retained .git directory is not a valid Git repository.',
        ) != '.':
            raise ValueError('Retained .git directory is not a valid Git repository.')
        if _raw_git(
            metadata, '--git-dir=.', 'config', '--local', '--get', 'core.bare',
            allow_missing=True,
            failure_message='Retained workspace Git configuration could not be read.',
        ) != 'false':
            raise ValueError('Retained workspace Git configuration is incomplete (core.bare).')
        if _raw_git(
            metadata, '--git-dir=.', 'config', '--local', '--get', 'core.worktree',
            allow_missing=True,
            failure_message='Retained workspace Git configuration could not be read.',
        ) != '..':
            raise ValueError('Retained workspace Git configuration is incomplete (core.worktree).')
        info_fd = os.open('info', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=metadata)
        try:
            exclude_bytes = _read_regular_file(info_fd, 'exclude')
        finally:
            os.close(info_fd)
        if exclude_bytes != _WORKSPACE_GIT_EXCLUDE.encode():
            raise ValueError('Retained workspace Git exclusion rules in .git/info/exclude do not match expected exclusions.')
        # Missing .gitignore is acceptable when exact info/exclude rules and
        # check-ignore probes hold, avoiding a wedge after a crash between writes.
        try:
            gitignore_bytes = _read_regular_file(root, '.gitignore')
        except FileNotFoundError:
            gitignore_bytes = None
        if gitignore_bytes is not None:
            gitignore_text = gitignore_bytes.decode('utf-8', errors='replace').lstrip('\ufeff')
            if any(line.startswith('!') for line in gitignore_text.splitlines()):
                raise ValueError('Preserved .gitignore contains negation rules that may override workspace exclusions. Review .gitignore; existing files and Git metadata were retained.')
    probes = ['.amplifier/settings.yaml', '.env', 'keys.env', 'project-check/source.txt',
              *[row['directory'] + '/source.txt' for row in value['repositories']]]
    for probe in probes:
        # Higher-precedence negations in a preserved .gitignore can
        # override info/exclude. Refuse protected readiness, not files.
        if _raw_git(
            root, 'check-ignore', '--no-index', '--', probe,
            allow_missing=True,
            failure_message='Local workspace Git exclusion check failed. Verify that Git is installed and inspect .git before retrying.',
        ) != probe:
            raise ValueError('Preserved ignore rules override workspace exclusions. Review .gitignore; existing files and Git metadata were retained.')
    after = os.stat('.git', dir_fd=root, follow_symlinks=False)
    if [after.st_dev, after.st_ino] != expected_identity:
        raise ValueError('Workspace Git location changed. Preserve and inspect the retained metadata.')


def _workspace_git(root, value, target):
    """Initialize only our allocated root; never reinitialize borrowed metadata."""
    saved = value.get('rootGit', {})
    if saved.get('status') in {'ready', 'preserved'}:
        return
    if saved and saved.get('status') != 'pending':
        raise ValueError('Workspace Git initialization was interrupted. Preserve and inspect .git; initialization was not replayed.')
    reuse_identity = saved.get('directoryIdentity') if saved.get('status') == 'pending' else None
    if reuse_identity:
        value['rootGit'] = {'status': 'running', 'directoryIdentity': reuse_identity}
        atomic(target, value)
    else:
        try:
            existing = os.stat('.git', dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing:
            if stat.S_ISLNK(existing.st_mode):
                raise ValueError('Existing workspace Git metadata is a symlink. It was preserved; no initialization was performed.')
            value['rootGit'] = {'status': 'preserved', 'note': 'Existing Git metadata and ignore rules were not modified.'}
            atomic(target, value)
            return
        # Reserve the Git directory exclusively before admission is persisted.
        os.mkdir('.git', mode=0o700, dir_fd=root)
        info = os.stat('.git', dir_fd=root, follow_symlinks=False)
        value['rootGit'] = {'status': 'running', 'directoryIdentity': [info.st_dev, info.st_ino]}
        atomic(target, value)
    try:
        metadata = os.open('.git', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            opened = os.fstat(metadata)
            if [opened.st_dev, opened.st_ino] != value['rootGit']['directoryIdentity']:
                raise ValueError('Workspace Git metadata changed during initialization. Preserve and inspect it.')
            if os.listdir(metadata):
                raise ValueError('Workspace Git metadata is not empty before initialization. Preserve and inspect it; borrowed Git was not modified.')
            # Run directly with metadata as pinned cwd and --git-dir=. so no
            # /proc/self/fd or /dev/fd git-dir spelling is needed.
            local_git_error = 'Local workspace Git initialization failed. Verify that Git is installed and inspect .git before retrying.'
            _raw_git(metadata, '--git-dir=.', 'init', '--template=', '--initial-branch=main', failure_message=local_git_error)
            # Persist a portable parent-relative worktree binding.
            _raw_git(metadata, '--git-dir=.', 'config', '--local', 'core.bare', 'false', failure_message=local_git_error)
            _raw_git(metadata, '--git-dir=.', 'config', '--local', 'core.worktree', '..', failure_message=local_git_error)
            # This is newly-owned metadata; never mutate a borrowed repository.
            status = _write_new(metadata, 'info', 'exclude', _WORKSPACE_GIT_EXCLUDE)
            if status != 'created':
                raise ValueError('Unexpected workspace Git exclusion file. Preserve and inspect it.')
            status = _write_new(root, '', '.gitignore', _WORKSPACE_GIT_EXCLUDE)
            _record_file(value, '.gitignore', status)
            if status == 'preserved':
                raise ValueError('Existing .gitignore was preserved. Its rules need review before workspace Git exclusions can be claimed safe; initialization was retained, not repeated.')
            _verify_workspace_git(root, metadata, value)
        finally:
            os.close(metadata)
        value['rootGit'].pop('note', None)
        value['rootGit']['status'] = 'ready'
        atomic(target, value)
    except (ValueError, OSError) as exc:
        value['rootGit']['status'] = 'unknown'
        value['rootGit']['note'] = str(exc) if isinstance(exc, ValueError) else 'Workspace Git initialization did not finish. Inspect retained setup before retrying.'
        atomic(target, value)
        raise


def run(home, identity, progress=None):
    target = receipt_path(home, identity)
    with FileLock(str(target) + '.lock', timeout=0):
        value = inspect(home, identity)
        if value['status'] != 'pending':
            return value
        _validate_created_directory(value)
        root = os.open(value['path'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(root)
            if [info.st_dev, info.st_ino] != value['directoryIdentity']:
                raise ValueError('The workspace folder changed. No setup was performed.')
            starter = value['starter']
            value.update(status='running', revision=value['revision'] + 1)
            atomic(target, value)
            if not value.get('scaffolded'):
                if starter.get('scratch'):
                    from .workspace_starters import SCRATCH_TEMPLATE
                    status = _write_new(root, '', 'SCRATCH.md', SCRATCH_TEMPLATE)
                    _record_file(value, 'SCRATCH.md', status)
                if starter['instructions']:
                    status = _write_new(root, '', 'AGENTS.md', starter['instructions'] + '\n')
                    _record_file(value, 'AGENTS.md', status)
                    # The host loads .amplifier/AGENTS.md automatically. The
                    # relative include keeps root guidance/memory portable.
                if starter['instructions']:
                    # Only include stable workspace guidance in .amplifier/AGENTS.md.
                    # Mutable SCRATCH.md stays on disk for on-demand reads so editing
                    # it never invalidates provider prompt caches or thinking bindings.
                    status = _write_new(root, '.amplifier', 'AGENTS.md', '@../AGENTS.md\n')
                    _record_file(value, '.amplifier/AGENTS.md', status)
                if starter['bundle'] or automatic_starter(starter):
                    import yaml
                    settings = {'bundle': {'releaseDefault': starter['id']}} if automatic_starter(starter) else {'bundle': {'active': starter['bundle']}}
                    if starter.get('bundleSource'):
                        settings['bundle']['added'] = {starter['bundle']: starter['bundleSource']}
                    status = _write_new(root, '.amplifier', 'settings.yaml', yaml.safe_dump(settings))
                    _record_file(value, '.amplifier/settings.yaml', status)
                if starter.get('rootGit'):
                    _workspace_git(root, value, target)
                # Mark even empty scaffolds to make repeated imports independent.
                value['scaffolded'] = True
                atomic(target, value)
                if progress:
                    if progress(json.loads(json.dumps(value))) is False:
                        value['status'] = 'interrupted'
                        atomic(target, value)
                        return value
            for row in value['repositories']:
                if row['status'] == 'ready':
                    continue
                if row['status'] in {'running', 'unknown'}:
                    row.update(status='unknown', error='Interrupted import retained; inspect it before any new import.')
                    continue
                try:
                    try:
                        existing = os.stat(row['directory'], dir_fd=root, follow_symlinks=False)
                    except FileNotFoundError:
                        if row.get('directoryIdentity'):
                            raise ValueError('The previously created repository folder is missing. Inspect it before retrying.')
                        os.mkdir(row['directory'], dir_fd=root)
                        existing = os.stat(row['directory'], dir_fd=root, follow_symlinks=False)
                    else:
                        if (not stat.S_ISDIR(existing.st_mode)
                                or row.get('directoryIdentity') != [existing.st_dev, existing.st_ino]):
                            raise ValueError('The destination folder already exists or changed. Its files were preserved.')
                    child = os.open(row['directory'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                    try:
                        opened = os.fstat(child)
                        if (opened.st_dev, opened.st_ino) != (existing.st_dev, existing.st_ino) or os.listdir(child):
                            raise ValueError('The repository folder changed or contains files. Inspect it before retrying.')
                        row.update(status='running', directoryIdentity=[opened.st_dev, opened.st_ino], error=None)
                        atomic(target, value)
                        args = ['clone', '--no-recurse-submodules']
                        if row['ref']:
                            args += ['--branch', row['ref']]
                        _git(child, *args, '--', row['url'], '.')
                        sha = _git(child, 'rev-parse', 'HEAD')
                        branch = _git(child, 'branch', '--show-current')
                        if _git(child, 'status', '--porcelain'):
                            raise ValueError('The imported repository has unexpected changes; its files were retained.')
                        current = os.stat(row['directory'], dir_fd=root, follow_symlinks=False)
                        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                            raise ValueError('The repository location changed during import. Inspect the retained work.')
                    finally:
                        os.close(child)
                    row.update(status='ready', sha=sha, branch=branch, error=None)
                except (OSError, ValueError) as exc:
                    row.update(status='failed', error=str(exc) if isinstance(exc, ValueError) else 'Repository setup failed; existing files were preserved.')
                    if row.get('directoryIdentity'):
                        try:
                            check = os.open(row['directory'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                            try:
                                if os.listdir(check):
                                    row['status'] = 'unknown'
                                    row['error'] += ' Retained files need inspection; no automatic reclone.'
                            finally:
                                os.close(check)
                        except OSError:
                            row['status'] = 'unknown'
                value['revision'] += 1
                atomic(target, value)
                if progress:
                    if progress(json.loads(json.dumps(value))) is False:
                        value['status'] = 'interrupted'
                        atomic(target, value)
                        return value
            _validate_created_directory(value)
            value.update(status='ready' if all(row['status'] == 'ready' for row in value['repositories']) else 'partial', error=None)
        except (ValueError, OSError) as exc:
            value.update(status='failed', error=str(exc) if isinstance(exc, ValueError) else 'Workspace scaffold could not be written. Existing files were preserved.')
        finally:
            os.close(root)
        value['revision'] += 1
        atomic(target, value)
        return value


def _reconcile_root_git(root, value):
    """Inspect retained workspace .git metadata read-only and qualify safe recovery."""
    root_git = value.get('rootGit')
    if not isinstance(root_git, dict) or root_git.get('status') not in {'unknown', 'running'}:
        return False, None
    try:
        try:
            existing = os.stat('.git', dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            value['rootGit'] = {
                'status': 'pending',
                'note': 'No .git directory exists; retry setup to initialize local workspace Git.',
            }
            return True, None
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
            message = 'Workspace .git is not a regular directory. Preserve and review .git before inspecting setup again.'
            value['rootGit'].update(status='unknown', note=message)
            return False, message
        metadata = os.open('.git', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            opened = os.fstat(metadata)
            if [opened.st_dev, opened.st_ino] != root_git.get('directoryIdentity'):
                message = 'Retained .git folder does not match setup metadata. Preserve and review .git before inspecting setup again.'
                value['rootGit'].update(status='unknown', note=message)
                return False, message
            if not os.listdir(metadata):
                value['rootGit'] = {
                    'status': 'pending',
                    'directoryIdentity': [opened.st_dev, opened.st_ino],
                    'note': 'Retained .git directory is empty; retry setup to initialize local workspace Git.',
                }
                return True, None
            _verify_workspace_git(root, metadata, value, require_config=True)
            value['rootGit'] = {
                'status': 'ready',
                'directoryIdentity': [opened.st_dev, opened.st_ino],
                'note': 'Verified retained local workspace Git and exclusions.',
            }
            return True, None
        finally:
            os.close(metadata)
    except (ValueError, OSError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else 'Retained .git metadata cannot be verified.'
        if not any(token in detail for token in ('.gitignore', 'Git could not be started', 'Verify that Git is installed', 'Preserve and review')):
            detail = f'{detail} Preserve and review .git before inspecting setup again.'
        value['rootGit'].update(status='unknown', note=detail)
        return False, detail


def reconcile(home, identity):
    """Qualify exact retained imports and workspace Git metadata using local, read-only checks."""
    target = receipt_path(home, identity)
    with FileLock(str(target) + '.lock', timeout=0):
        value = inspect(home, identity)
        _validate_created_directory(value)
        root = os.open(value['path'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            root_git_reconciled, root_git_error = _reconcile_root_git(root, value)
            for row in value['repositories']:
                if row['status'] not in {'unknown', 'running'}:
                    continue
                try:
                    fd = os.open(row['directory'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                    try:
                        opened = os.fstat(fd)
                        if [opened.st_dev, opened.st_ino] != row.get('directoryIdentity'):
                            raise ValueError('The retained folder changed. No import was adopted.')
                        if _git(fd, 'config', '--get', 'remote.origin.url') != row['url']:
                            raise ValueError('Repository source differs from the reviewed starter.')
                        if _git(fd, 'status', '--porcelain'):
                            raise ValueError('Retained import has changes. Preserve and review those files before retrying.')
                        sha = _git(fd, 'rev-parse', 'HEAD')
                        branch = _git(fd, 'branch', '--show-current')
                        if row['ref'] and _git(fd, 'rev-parse', row['ref']) != sha:
                            raise ValueError('The retained checkout does not match the requested ref.')
                        row.update(status='ready', sha=sha, branch=branch, error=None)
                    finally:
                        os.close(fd)
                except (ValueError, OSError) as exc:
                    row['error'] = str(exc) if isinstance(exc, ValueError) else 'Retained import cannot be verified. Files were not changed.'
            _validate_created_directory(value)
        finally:
            os.close(root)
        root_git_status = value.get('rootGit', {}).get('status')
        root_git_ready = root_git_status in {None, 'ready', 'preserved'}
        all_repos_ready = all(row['status'] == 'ready' for row in value['repositories'])
        if value.get('scaffolded') and root_git_ready and all_repos_ready:
            status = 'ready'
            value['error'] = None
        elif not value.get('scaffolded') and root_git_status == 'unknown':
            status = 'failed'
            if root_git_error:
                value['error'] = root_git_error
        else:
            status = 'partial'
            if root_git_error:
                value['error'] = root_git_error
            elif root_git_reconciled:
                value['error'] = next((row['error'] for row in value['repositories'] if row.get('error')), None)
        value.update(status=status, revision=value['revision'] + 1)
        atomic(target, value)
        return value
