"""Build-time inputs for Windows setup inside the sealed shared runtime.

The end-user installer downloads no tools from third parties. This producer
reuses the existing uv/Git pins and small stable command, not the old setup UI.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from windows_bootstrap_native import helper_inputs
from windows_consumer_release import command_source, compiler_identity
from windows_private_git import PIN, extract


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def acquire(url, checksum, cache, *, limit):
    """Producer cache of exact official bytes; not an installation resolver."""
    address = urlsplit(url)
    if address.scheme != 'https' or address.hostname not in {'github.com', 'raw.githubusercontent.com'} or address.username:
        raise ValueError('Windows tools require their exact public publisher URL')
    cache = Path(cache); cache.mkdir(parents=True, exist_ok=True)
    target = cache / checksum
    if target.is_symlink():
        raise ValueError('The build cache must contain ordinary files')
    if not target.exists():
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=cache, prefix='.download-', delete=False) as output:
                temporary = Path(output.name)
                request = urllib.request.Request(url, headers={'User-Agent': 'Amplifier-release'})
                with urllib.request.urlopen(request, timeout=120) as source:
                    if urlsplit(source.url).scheme != 'https':
                        raise ValueError('A tool download left HTTPS')
                    count = 0
                    while block := source.read(1 << 20):
                        count += len(block)
                        if count > limit:
                            raise ValueError('A tool download exceeded its bound')
                        output.write(block)
            if digest(temporary) != checksum:
                raise ValueError('A Windows build input differs from its pinned checksum')
            temporary.replace(target)
        finally:
            # Windows cannot unlink this file until its writer has closed.
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    if target.stat().st_size > limit or digest(target) != checksum:
        raise ValueError('A Windows build input differs from its pinned checksum')
    return target


def prepare(destination: Path, cache: Path, target: str) -> dict:
    if target != 'windows-x86_64' or sys.platform != 'win32':
        raise ValueError('The current Windows tools require a native Windows x64 producer')
    destination, cache = Path(destination), Path(cache)
    output = destination / 'setup/windows'
    output.mkdir(parents=True, exist_ok=False)
    helpers = helper_inputs(ROOT / 'scripts')
    uv_archive = acquire(helpers['urls'][0], helpers['hashes'][0], cache, limit=128 << 20)
    uv = output / 'uv'; uv.mkdir()
    with zipfile.ZipFile(uv_archive) as source:
        entries = [entry for entry in source.infolist() if entry.filename == 'uv.exe']
        if len(entries) != 1 or not 0 < entries[0].file_size <= 128 << 20:
            raise ValueError('The pinned uv archive lacks its executable')
        with source.open(entries[0]) as incoming, (uv / 'uv.exe').open('xb') as outgoing:
            shutil.copyfileobj(incoming, outgoing, 1 << 20)
    for name, checksum in helpers['licenses'].items():
        notice = acquire(helpers['licenseSource'] + '/' + name, checksum, cache, limit=1 << 20)
        shutil.copyfile(notice, uv / name)
    git_archive = acquire(PIN['url'], PIN['sha256'], cache, limit=256 << 20)
    git = output / 'git'; git.mkdir()
    extracted = extract(git_archive, git)
    notice = acquire(PIN['license'], PIN['licenseSha256'], cache, limit=1 << 20)
    shutil.copyfile(notice, git / 'COPYING')
    compiler = Path(os.environ['WINDIR']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    compiler_proof = compiler_identity(compiler)
    native_source = command_source(ROOT / 'scripts')
    launcher = output / 'amplifier-unified.exe'
    with tempfile.TemporaryDirectory(prefix='amplifier-command-', dir=cache) as temporary:
        source = Path(temporary) / 'Command.cs'; source.write_bytes(native_source)
        subprocess.run([str(compiler), '/nologo', '/target:exe', '/platform:x64', '/optimize+',
                        '/out:' + str(launcher), str(source)], check=True, capture_output=True,
                       timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
    if not 0 < launcher.stat().st_size <= 1 << 20 or launcher.read_bytes()[:2] != b'MZ':
        raise ValueError('The stable Windows command is invalid')
    if digest(compiler) != compiler_proof['sha256']:
        raise ValueError('The Windows compiler changed during composition')
    return {'schemaVersion': 1, 'target': target,
            'uv': {'version': helpers['versions'][0], 'archiveSha256': helpers['hashes'][0]},
            'git': {'version': PIN['version'], 'archiveSha256': PIN['sha256'], **extracted},
            'command': {'sha256': digest(launcher), 'sourceSha256': hashlib.sha256(native_source).hexdigest(),
                        'compiler': compiler_proof}}
