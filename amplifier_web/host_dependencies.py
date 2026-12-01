"""Locate installation helpers in terminals and background services.

Use setup's own Windows helper, or the existing terminal/service search. Never
search a workspace, read shell startup files, or resolve dispatcher symlinks.
"""
import os
from pathlib import Path
import shutil
import sys


class MissingHostDependency(RuntimeError):
    """Safe, app-authored guidance; may be shown during provider sign-in."""


def private_shell(home=None):
    """This Windows installation's own Git for Windows shell folder, if present.

    Setup keeps complete Git for Windows beside the app data. The agent's shell
    tool takes the first bash on PATH, and System32's bash.exe only starts WSL.
    """
    home = home or os.environ.get('AMPLIFIER_WEB_HOME')
    if sys.platform != 'win32' or not home:
        return None
    root = Path(home).parent
    from .windows_consumer_paths import BINDING, from_home
    if os.path.lexists(Path(home) / BINDING):
        root = from_home(home)
    folder = root / 'git' / 'bin'
    if (root / 'consumer-install.json').is_file() and (folder / 'bash.exe').is_file():
        return str(folder)
    return None


def tool_path(path=None):
    current = os.environ.get('PATH', os.defpath) if path is None else path
    entries = current.split(os.pathsep) if current else os.defpath.split(os.pathsep)
    shell = private_shell()
    if shell:
        # Derived at every host start, not only from the saved task definition:
        # an installation refreshed by setup needs no new registration.
        entries = [shell, *(entry for entry in entries if entry.casefold() != shell.casefold())]
    additions = [Path.home() / '.local/bin', Path.home() / '.cargo/bin']
    if sys.platform == 'darwin':
        additions += [Path('/opt/homebrew/bin'), Path('/usr/local/bin')]
    for directory in additions:
        if str(directory) not in entries:
            entries.append(str(directory))
    return os.pathsep.join(entries)


def prepare_environment():
    # Include absent standard directories: a later helper installation becomes
    # visible to the running service on its next preparation attempt.
    os.environ['PATH'] = tool_path()
    if sys.platform == 'win32':
        # Windows program lookup otherwise tries the current folder before PATH.
        # For a host or worker that folder is a workspace: a file named bash,
        # git or uv there must never be chosen. Workers inherit this.
        os.environ.setdefault('NoDefaultCurrentDirectoryInExePath', '1')


def require_uv(home=None):
    # The consumer launcher gives its host this same fixed helper before PATH
    # (windows_consumer.installation/environment). A new terminal lacks that
    # process-only PATH. Like private_shell, adopt it only for a marked install.
    home = home or os.environ.get('AMPLIFIER_WEB_HOME')
    if sys.platform == 'win32' and home:
        root = Path(home).parent
        from .windows_consumer_paths import BINDING, from_home
        if os.path.lexists(Path(home) / BINDING):
            root = from_home(home)
        helper = root / 'uv' / 'uv.exe'
        if (root / 'consumer-install.json').is_file() and helper.is_file():
            return str(helper)
    executable = shutil.which('uv')
    if not executable:
        executable = shutil.which('uv', path=tool_path())
    if executable:
        return executable
    raise MissingHostDependency(
        "Amplifier cannot find its setup helper (uv) on the computer running the app. "
        "Run the Amplifier installer again as the same user, then retry. "
        "If uv works in a terminal but is installed in a custom location, refresh the "
        "background service with amplifier-unified service install --replace, keeping "
        "any original --data-dir and --workspace options. Your saved chats are kept.")
