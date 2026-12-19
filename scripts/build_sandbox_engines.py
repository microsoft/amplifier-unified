#!/usr/bin/env python3
"""Prepare and build the original application's selected native engines.

Application preparation reuses the maintained checksum-verifying downloader.
The build itself stays offline. Build trees and logs stay outside the ordinary-file
runtime prefix; the existing native audit/signing owners seal it.
"""
from __future__ import annotations

import argparse
import bz2
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import zipfile
from urllib.parse import urlsplit

from consumer_native_dependencies import LINUX_SYSTEM, elf_commands, audit_linux_engines, commands as macho_commands

ROOT = Path(__file__).resolve().parents[1]
SELECTION = ROOT / 'components/sandbox-engines.source.json'
TARGETS = {'Linux': {'aarch64': 'linux-aarch64', 'x86_64': 'linux-x86_64'},
           'Darwin': {'arm64': 'darwin-aarch64', 'x86_64': 'darwin-x86_64'}}


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2) + '\n').encode()


def inventory(root):
    rows = []
    for path in sorted(Path(root).rglob('*')):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'Engine prefix must contain ordinary files: {path}')
        rows.append({'path': path.relative_to(root).as_posix(), 'sha256': digest(path),
                     'bytes': info.st_size, 'executable': bool(info.st_mode & 0o111)})
    if not rows:
        raise ValueError('Empty engine prefix')
    return rows


def native_target(target, minimum):
    actual = TARGETS.get(platform.system(), {}).get(platform.machine())
    if target != actual:
        raise ValueError('Engine producer requires the exact native platform; no cross compilation')
    if target.startswith('darwin-') and not re.fullmatch(r'[0-9]+(?:\.[0-9]+){1,2}', minimum or ''):
        raise ValueError('Specify the already qualified macOS deployment target explicitly')
    if target.startswith('linux-') and minimum:
        raise ValueError('macOS deployment target does not apply to Linux')


def acquire_sources(selection, cache, sources, target, record=None):
    """Reuse exact official archives and the standard safe-data tar filter."""
    from package_consumer_host import python_support
    support = python_support()
    rows = [row for row in selection['sources'] if target.split('-')[0] in row['platforms']]
    for row in rows:
        url = urlsplit(row['url'])
        if (url.scheme != 'https' or not url.netloc or url.username or url.password
                or url.query or url.fragment or type(row.get('size')) is not int or row['size'] <= 0
                or not re.fullmatch('[a-f0-9]{64}', row['sha256'])
                or any(PurePosixPath(row[key]).name != row[key] or row[key] in ('', '.', '..')
                       or '\\' in row[key] for key in ('archive', 'directory'))):
            raise ValueError('Engine source needs a pinned official HTTPS archive, size and directory')
    record = {} if record is None else record
    if target.startswith('darwin-'):
        import ssl
        import certifi
        record['acquisition'] = {'stage': 'trust'}
        context = ssl.create_default_context()
        paths = ssl.get_default_verify_paths()
        record['tls'] = {'python': sys.executable, 'defaultCafile': paths.cafile,
                         'defaultCapath': paths.capath, 'bundledCafile': certifi.where(),
                         'certificates': context.cert_store_stats(),
                         'checkHostname': context.check_hostname, 'verifyMode': int(context.verify_mode)}
    if sources.is_symlink() or (sources.exists() and not sources.is_dir()):
        raise ValueError('Use an ordinary extracted source directory')
    sources.mkdir(parents=True, exist_ok=True)
    excluded = {(v['source'], v['path']): v['target'] for v in selection['excludedSourceLinks']}
    for row in rows:
        # Use canonical archives for pinned sources whose mirror endpoints
        # redirect to broken TLS chains (ftpmirror.gnu.org) or return 404
        # (mirrors.edge.kernel.org for dtc-1.8.1), without changing the
        # pinned SHA-256, size, or content selection.
        download_url = {
            'https://ftpmirror.gnu.org/xorriso/xorriso-1.5.8.pl02.tar.gz':
                'https://ftp.gnu.org/gnu/xorriso/xorriso-1.5.8.pl02.tar.gz',
            'https://mirrors.edge.kernel.org/pub/software/utils/dtc/dtc-1.8.1.tar.xz':
                'https://www.kernel.org/pub/software/utils/dtc/dtc-1.8.1.tar.xz',
        }.get(row['url'], row['url'])
        acquisition = {'source': row['name'], 'url': row['url'], 'downloadUrl': download_url,
                       'sha256': row['sha256'], 'size': row['size']}
        record.setdefault('acquisitionSources', []).append(acquisition)
        record['acquisition'] = {'stage': 'download', 'source': row['name'], 'url': row['url']}
        if download_url != row['url']:
            record['acquisition']['downloadUrl'] = download_url
        archive = support.download({'filename': row['archive'], 'url': download_url,
                                    'sha256': row['sha256'], 'size': row['size']}, cache)
        record['acquisition']['stage'] = 'extract'
        source = sources / row['directory']
        if source.is_symlink() or (source.exists() and not source.is_dir()):
            raise ValueError('Use an ordinary extracted source root')
        if source.exists():
            continue  # The offline producer verifies every retained member before use.

        def source_filter(member, destination):
            name = PurePosixPath(member.name)
            if (name.is_absolute() or not name.parts or '..' in name.parts or '\\' in member.name
                    or name.parts[0] != row['directory']):
                raise ValueError('Unexpected source archive path')
            relative = name.relative_to(row['directory']).as_posix()
            omitted = excluded.get((row['name'], relative))
            if omitted is not None:
                if not member.issym() or member.linkname != omitted:
                    raise ValueError('Excluded firmware-build link differs')
                return None
            return tarfile.data_filter(member, destination)

        with tarfile.open(archive, 'r:*') as incoming:
            incoming.extractall(sources, filter=source_filter)


def prepare_application(args):
    """Bind the exact app before acquiring or building any engine inputs."""
    from build_consumer_candidate import application_wheel
    from package_consumer_host import sandbox_engine_selection
    record = {'schemaVersion': 1, 'target': args.target, 'applicationSource': args.application_source,
              'producerSha256': digest(__file__), 'status': 'checking'}
    receipt = args.preparation_receipt
    receipt.parent.mkdir(parents=True, exist_ok=True)
    with receipt.open('xb') as stream:
        stream.write(json_bytes(record))
    try:
        wheel = application_wheel(args.application_distributions, args.application_source)
        record['applicationWheel'] = {'name': wheel.path.name, 'sha256': wheel.sha256}
        content = sandbox_engine_selection(wheel.path)
        record['selectionSha256'] = hashlib.sha256(content).hexdigest() if content is not None else None
        if content is None or args.target.startswith('windows-'):
            record.update(status='skipped', reason=('historical-application' if content is None else 'native-windows'))
            return False
        if content != SELECTION.read_bytes():
            raise ValueError('Engine producer selection differs from the original application')
        native_target(args.target, args.macos_deployment_target)
        record['macosDeploymentTarget'] = args.macos_deployment_target
        selection = json.loads(content)
        record['sources'] = [{key: row[key] for key in ('name', 'version', 'url', 'archive', 'sha256', 'size')}
                             for row in selection['sources'] if args.target.split('-')[0] in row['platforms']]
        record['status'] = 'acquiring'
        receipt.write_bytes(json_bytes(record))
        acquire_sources(selection, args.cache, args.sources, args.target, record)
        record.pop('acquisition', None)
        record['status'] = 'prepared'
        return True
    except BaseException as error:
        record.update(status='failed', failure={'type': type(error).__name__, 'message': str(error)})
        raise
    finally:
        receipt.write_bytes(json_bytes(record))


def verify_sources(selection, cache, sources, target):
    """Bind extracted inputs to every original archive member, not a saved assertion."""
    result = []
    excluded = {(v['source'], v['path']): v['target'] for v in selection['excludedSourceLinks']}
    for row in selection['sources']:
        if target.split('-')[0] not in row['platforms']:
            continue
        archive, source = cache / row['archive'], sources / row['directory']
        if (archive.is_symlink() or not archive.is_file() or digest(archive) != row['sha256']
                or archive.stat().st_size != row['size']):
            raise ValueError('Source archive differs: ' + row['name'])
        if source.is_symlink() or not source.is_dir():
            raise ValueError('Missing ordinary extracted source: ' + row['name'])
        members, expected = [], set()
        with tarfile.open(archive, 'r:*') as tar:
            for member in tar:
                name = Path(member.name)
                if name.is_absolute() or '..' in name.parts or name.parts[0] != row['directory']:
                    raise ValueError('Unexpected source archive path')
                relative = name.relative_to(row['directory']).as_posix()
                if relative == '.':
                    continue
                destination = source / relative
                expected.add(relative)
                skip = excluded.get((row['name'], relative))
                if skip:
                    if not member.issym() or member.linkname != skip or destination.exists() or destination.is_symlink():
                        raise ValueError('Excluded firmware-build link differs')
                    continue
                if not destination.resolve().is_relative_to(source.resolve()):
                    raise ValueError('Extracted source escapes its directory')
                if member.isdir():
                    if destination.is_symlink() or not destination.is_dir():
                        raise ValueError('Extracted source directory differs')
                    continue
                if member.issym():
                    # tarfile's safe data filter removes a trailing directory slash.
                    # Keep the exact target apart from that spelling normalization.
                    if not destination.is_symlink() or os.readlink(destination).rstrip('/') != member.linkname.rstrip('/'):
                        raise ValueError('Extracted source link differs: ' + relative)
                    members.append({'path': relative, 'link': member.linkname})
                elif member.isfile() or member.islnk():
                    if destination.is_symlink() or not destination.is_file():
                        raise ValueError('Extracted source file differs: ' + relative)
                    with tar.extractfile(member) as stream:
                        wanted = hashlib.file_digest(stream, 'sha256').hexdigest()
                    if digest(destination) != wanted:
                        raise ValueError('Extracted source content differs: ' + relative)
                    members.append({'path': relative, 'sha256': wanted})
                else:
                    raise ValueError('Special source archive member')
        extras = {p.relative_to(source).as_posix() for p in source.rglob('*')} - expected
        if extras:
            raise ValueError('Unrecorded extracted source entries in ' + row['name'] + ': ' + str(sorted(extras)[:3]))
        result.append({'name': row['name'], 'version': row['version'], 'url': row['url'],
                       'archiveSha256': row['sha256'],
                       'sourceTreeSha256': hashlib.sha256(json_bytes(members)).hexdigest()})
    return result


def copy_contained(source, destination, root):
    resolved = source.resolve(strict=True)
    if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
        raise ValueError('Engine library is absent or escapes its install prefix')
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(resolved, destination)
    destination.chmod(stat.S_IMODE(resolved.stat().st_mode))


def mac_library_name(name, stage):
    """Never substitute a same-named local library for a foreign build input."""
    path = Path(name)
    if name.startswith('@rpath/') and name.removeprefix('@rpath/') == path.name:
        return path.name
    if path.is_absolute() and path.parent == stage / 'lib':
        return path.name
    raise ValueError('Mac engine imported a library outside the selected build prefix')


def qemu_options(target, stage):
    flags = [f'--prefix={stage}', '--libdir=lib', '--datadir=share', f'--python={sys.executable}',
             f'--target-list={target.split("-")[1]}-softmmu', '--disable-download',
             '--without-default-features', '--enable-system', '--enable-tools',
             '--enable-tcg', '--enable-pixman', '--enable-vnc', '--enable-tpm', '--enable-fdt',
             '--enable-relocatable', '--disable-slirp', '--disable-vmnet', '--disable-gtk',
             '--disable-sdl', '--disable-docs', '--disable-guest-agent', '--disable-modules',
             '--disable-debug-info']
    flags += ['--enable-kvm', '--enable-seccomp'] if target.startswith('linux-') else ['--enable-hvf']
    return flags


class Producer:
    def __init__(self, args):
        self.args = args
        self.work = args.work.resolve()
        self.stage = self.work / 'install'
        self.selection = json.loads(SELECTION.read_bytes())
        self.sources = {r['name']: args.sources.resolve() / r['directory'] for r in self.selection['sources']}
        self.record = {'schemaVersion': 1, 'target': args.target,
                       'selectionSha256': digest(SELECTION), 'producerSha256': digest(__file__),
                       'macosDeploymentTarget': args.macos_deployment_target,
                       'commands': [], 'status': 'building'}
        self.env = {k: v for k, v in os.environ.items() if k not in {
            'CC', 'CXX', 'CFLAGS', 'CXXFLAGS', 'CPPFLAGS', 'LDFLAGS', 'LIBS', 'LIBRARY_PATH',
            'CPATH', 'C_INCLUDE_PATH', 'CPLUS_INCLUDE_PATH', 'LD_LIBRARY_PATH', 'LD_PRELOAD',
            'DYLD_LIBRARY_PATH', 'DYLD_FALLBACK_LIBRARY_PATH', 'PKG_CONFIG_PATH', 'PKG_CONFIG_LIBDIR',
            'PYTHONPATH', 'PYTHONHOME', 'MACOSX_DEPLOYMENT_TARGET'}}
        self.env.update({'PYTHONDONTWRITEBYTECODE': '1', 'PIP_NO_INDEX': '1',
                         'PKG_CONFIG_PATH': str(self.stage / 'lib/pkgconfig'),
                         'PKG_CONFIG_LIBDIR': str(self.stage / 'lib/pkgconfig'),
                         'CFLAGS': '-O2', 'CXXFLAGS': '-O2',
                         'CPPFLAGS': f'-I{self.stage}/include', 'LDFLAGS': f'-L{self.stage}/lib'})
        if args.macos_deployment_target:
            self.env['MACOSX_DEPLOYMENT_TARGET'] = args.macos_deployment_target
            self.env['LDFLAGS'] += ' -Wl,-headerpad_max_install_names'
        self.log_dir = self.work / 'logs'
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.attempt = 1 + len(list(self.log_dir.glob('attempt-*.json')))
        self.attempt_file = self.log_dir / f'attempt-{self.attempt:03}.json'
        self.checkpoints = self.work / 'completed'
        self.checkpoints.mkdir(exist_ok=True)

    def save(self):
        self.attempt_file.write_bytes(json_bytes(self.record))

    def run(self, command, cwd=None, env=None):
        command = [str(v) for v in command]
        log = self.log_dir / f'{self.attempt:03}-{len(self.record["commands"]):03}.log'
        entry = {'argv': command, 'cwd': str(cwd or self.work), 'log': str(log)}
        self.record['commands'].append(entry)
        self.save()
        start = time.monotonic()
        with log.open('wb') as output:
            result = subprocess.run(command, cwd=cwd or self.work, env=env or self.env,
                                    stdout=output, stderr=subprocess.STDOUT, check=False)
        entry.update({'exitCode': result.returncode, 'seconds': round(time.monotonic() - start, 3),
                      'logSha256': digest(log)})
        if result.returncode:
            # Keep the original failure classifiable in the finite attempt receipt.
            with log.open('rb') as stream:
                stream.seek(max(0, log.stat().st_size - 16 * 1024))
                entry['failureTail'] = stream.read().decode('utf-8', errors='replace')
        self.save()
        if result.returncode:
            raise RuntimeError(f'Engine command failed ({result.returncode}); original log: {log}')
        return log.read_text(errors='replace')

    def package(self, name, commands, env=None):
        """Reuse only a completed identical dependency recipe in this owned build."""
        directory = self.work / 'build' / name
        directory.mkdir(parents=True, exist_ok=True)
        build_outputs = ([directory / ('qemu-system-' + self.args.target.split('-')[1]), directory / 'qemu-img']
                         if name == 'qemu' else [])
        recipe = {'source': next(r for r in self.record['sources'] if r['name'] == name),
                  'commands': [[str(v) for v in c] for c in commands],
                  'environment': env or self.env, 'tools': self.record['tools']}
        # Only build inputs, never credentials or unrelated caller environment, enter receipts.
        recipe['environment'] = {k: v for k, v in recipe['environment'].items()
                                 if k in {'CFLAGS', 'CXXFLAGS', 'CPPFLAGS', 'LDFLAGS', 'PKG_CONFIG_PATH',
                                          'PKG_CONFIG_LIBDIR', 'MACOSX_DEPLOYMENT_TARGET', 'GPERF'}}
        token = hashlib.sha256(json_bytes(recipe)).hexdigest()
        marker = self.checkpoints / (name + '.json')
        if marker.exists():
            prior = json.loads(marker.read_bytes())
            if prior['recipeSha256'] != token:
                raise ValueError('Completed dependency recipe changed: ' + name)
            if build_outputs:
                rows = prior.get('buildFiles', [])
                if [row.get('path') for row in rows] != [p.relative_to(self.work).as_posix() for p in build_outputs]:
                    raise ValueError('Completed QEMU checkpoint does not bind its executables')
                for path, row in zip(build_outputs, rows):
                    if path.is_symlink() or not path.is_file() or digest(path) != row.get('sha256'):
                        raise ValueError('Completed QEMU executable changed: ' + path.name)
            for row in prior['files']:
                path = self.stage / row['path']
                if not path.is_file() or digest(path) != row['sha256']:
                    raise ValueError('Completed dependency changed: ' + name)
            self.record.setdefault('reusedDependencies', []).append({'name': name, 'receiptSha256': digest(marker)})
            self.save()
            return
        before = {p.relative_to(self.stage).as_posix(): digest(p) for p in self.stage.rglob('*') if p.is_file()}
        print('Building ' + name, flush=True)
        for command in commands:
            self.run(command, directory, env)
        # Meson leaves this empty lock in its input tree, even with downloads off.
        # The selected extracted trees belong exclusively to this producer.
        lock = self.sources[name] / 'subprojects/.wraplock'
        if lock.exists() or lock.is_symlink():
            info = lock.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ValueError('Unexpected Meson source lock')
            lock.unlink()
        if name == 'qemu':
            # QEMU enumerates its image tests during configuration, creating this
            # empty directory even when only the two selected tools are built.
            scratch = self.sources[name] / 'tests/qemu-iotests/scratch'
            if scratch.is_symlink():
                raise ValueError('Unexpected QEMU source scratch link')
            if scratch.exists():
                scratch.rmdir()  # Refuse any contents; never walk or delete them.
        files = [{'path': p.relative_to(self.stage).as_posix(), 'sha256': digest(p)}
                 for p in self.stage.rglob('*') if p.is_file()
                 and before.get(p.relative_to(self.stage).as_posix()) != digest(p)]
        proof = {'recipeSha256': token, 'recipe': recipe, 'files': files, 'attempt': self.attempt}
        if build_outputs:
            if any(path.is_symlink() or not path.is_file() for path in build_outputs):
                raise ValueError('QEMU build did not produce ordinary executables')
            proof['buildFiles'] = [{'path': p.relative_to(self.work).as_posix(), 'sha256': digest(p)}
                                   for p in build_outputs]
        marker.write_bytes(json_bytes(proof))

    def meson(self, name, options):
        source, directory = self.sources[name], self.work / 'build' / name
        flags = ['--prefix=' + str(self.stage), '--libdir=lib', '--buildtype=release',
                 '--wrap-mode=nodownload', '-Ddefault_library=shared']
        if self.args.target.startswith('linux-'):
            flags += ['-Dc_link_args=[\'-Wl,-rpath,$ORIGIN/../lib\']']
        setup = [sys.executable, '-B', str(self.work / 'meson/meson.py'), 'setup', str(directory), str(source), *flags, *options]
        self.package(name, [setup, ['ninja', '-j', str(self.args.jobs), '-C', directory],
                            ['ninja', '-C', directory, 'install']])

    def cmake(self, name, options):
        directory = self.work / 'build' / name
        flags = ['-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_INSTALL_PREFIX=' + str(self.stage),
                 '-DCMAKE_INSTALL_LIBDIR=lib', '-DBUILD_SHARED_LIBS=ON']
        if self.args.target.startswith('linux-'):
            flags += ['-DCMAKE_INSTALL_RPATH=$ORIGIN/../lib']
        else:
            flags += ['-DCMAKE_OSX_DEPLOYMENT_TARGET=' + self.args.macos_deployment_target,
                      '-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-headerpad_max_install_names']
        self.package(name, [['cmake', '-S', self.sources[name], '-B', directory, '-G', 'Ninja', *flags, *options],
                            ['cmake', '--build', directory, '-j', str(self.args.jobs)],
                            ['cmake', '--install', directory]])

    def autotools(self, name, options, *, generated_gperf=False):
        env = dict(self.env)
        if generated_gperf:
            env['GPERF'] = shutil.which('gperf') or '/usr/bin/false'
        ldflags = env['LDFLAGS']
        if self.args.target.startswith('linux-'):
            # Make turns $$ into $, and the shell quotes preserve the loader token.
            ldflags += " -Wl,-rpath,'$$ORIGIN/../lib'"
        self.package(name, [[self.sources[name] / 'configure', '--prefix=' + str(self.stage),
                             '--libdir=' + str(self.stage / 'lib'), *options],
                            ['make', '-j', str(self.args.jobs), 'LDFLAGS=' + ldflags],
                            ['make', 'install', 'LDFLAGS=' + ldflags]], env)

    def build(self):
        native_target(self.args.target, self.args.macos_deployment_target)
        if self.args.target not in self.selection['targets']:
            raise ValueError('Target is not selected')
        prefix = self.args.prefix.resolve()
        if prefix.name != 'sandbox' or prefix.parent.name != 'runtime':
            raise ValueError('Use the ordinary payload/runtime/sandbox prefix')
        if prefix.exists() or self.args.receipt.exists():
            raise ValueError('Never replace an existing prefix or build receipt')
        if self.args.receipt.resolve().is_relative_to(prefix) or self.work.is_relative_to(prefix):
            raise ValueError('Build records must remain outside the runtime prefix')
        self.record['sources'] = verify_sources(self.selection, self.args.cache.resolve(), self.args.sources.resolve(), self.args.target)
        self.record['tools'] = {name: self.run(command).strip() for name, command in {
            'compiler': ['cc', '--version'], 'cxx': ['c++', '--version'], 'ninja': ['ninja', '--version'],
            'cmake': ['cmake', '--version'], 'make': ['make', '--version'], 'pkg-config': ['pkg-config', '--version'],
            'python': [sys.executable, '--version']}.items()}
        # Configure inherits these build-only packages. Check before compiling
        # dependencies, and retain their actual versions with the existing tools.
        self.record['tools']['python-packaging'] = self.run([
            sys.executable, '-B', '-c', 'from importlib.metadata import version; '
            'print("\\n".join(name + "==" + version(name) for name in ("pip", "setuptools", "wheel")))']).strip()
        if self.args.target.startswith('darwin-'):
            self.record['tools']['sdk'] = self.run(['xcrun', '--show-sdk-version']).strip()
        qemu = self.sources['qemu']
        for tool in self.selection['buildTools'].values():
            if digest(qemu / tool['path']) != tool['sha256']:
                raise ValueError('Vendored build tool differs')
        meson = self.work / 'meson'
        if not meson.exists():
            with zipfile.ZipFile(qemu / self.selection['buildTools']['meson']['path']) as wheel:
                wheel.extractall(meson)
            (meson / 'meson.py').write_text('from mesonbuild.mesonmain import main\nraise SystemExit(main())\n')
        self.stage.mkdir(exist_ok=True)
        self.cmake('zlib', ['-DZLIB_BUILD_TESTING=OFF', '-DZLIB_BUILD_STATIC=OFF'])
        self.cmake('pcre2', ['-DPCRE2_BUILD_TESTS=OFF', '-DPCRE2_BUILD_PCRE2GREP=OFF',
                              '-DPCRE2_SUPPORT_LIBZ=OFF', '-DPCRE2_SUPPORT_LIBBZ2=OFF', '-DPCRE2_SUPPORT_LIBREADLINE=OFF'])
        self.autotools('libffi', ['--disable-static', '--disable-docs', '--disable-multi-os-directory'])
        if self.args.target.startswith('darwin-'):
            self.meson('proxy-libintl-mac', [])
        self.meson('glib', ['-Dtests=false', '-Dinstalled_tests=false', '-Ddocumentation=false',
                            '-Dintrospection=disabled', '-Dman-pages=disabled', '-Dselinux=disabled',
                            '-Dlibmount=disabled', '-Dsysprof=disabled', '-Ddtrace=disabled',
                            '-Dsystemtap=disabled', '-Dlibelf=disabled', '-Dnls=disabled'])
        self.meson('dtc-libfdt', ['-Dtools=false', '-Dtests=false', '-Dpython=disabled', '-Dyaml=disabled'])
        self.meson('pixman', ['-Dtests=disabled', '-Ddemos=disabled', '-Dgtk=disabled', '-Dlibpng=disabled', '-Dopenmp=disabled'])
        if self.args.target.startswith('linux-'):
            self.autotools('libseccomp-linux', ['--disable-static'], generated_gperf=True)
        self.autotools('xorriso', ['--disable-shared', '--enable-static', '--disable-libreadline',
                                  '--disable-libedit', '--disable-libacl', '--disable-xattr',
                                  '--disable-libbz2', '--disable-libcdio', '--disable-external-filters',
                                  '--disable-launch-frontend', '--disable-debug'])
        flags = qemu_options(self.args.target, self.stage)
        flags += [f'--extra-cflags=-I{self.stage}/include', f'--extra-cxxflags=-I{self.stage}/include',
                  '--extra-ldflags=' + self.env['LDFLAGS'] +
                  (' -Wl,-rpath,$ORIGIN/../lib' if self.args.target.startswith('linux-') else '')]
        self.package('qemu', [[qemu / 'configure', *flags],
                              ['ninja', '-j', str(self.args.jobs), 'qemu-system-' + self.args.target.split('-')[1], 'qemu-img']])
        self.capture(prefix)
        self.record['inventory'] = inventory(prefix)
        if self.args.target.startswith('linux-'):
            self.record['dependencyAudit'] = audit_linux_engines(prefix.parents[1], target=self.args.target)
        self.record['status'] = 'built'
        self.record['signed'] = False
        self.record['guestQualified'] = False
        self.args.receipt.parent.mkdir(parents=True, exist_ok=True)
        self.args.receipt.write_bytes(json_bytes(self.record))
        self.save()
        print(str(self.args.receipt), flush=True)

    def capture(self, prefix):
        architecture = self.args.target.split('-')[1]
        for name in ['qemu-system-' + architecture, 'qemu-img']:
            copy_contained(self.work / 'build/qemu' / name, prefix / 'bin' / name, self.work / 'build/qemu')
            if self.args.target.startswith('linux-'):
                # Use the pinned Meson's ordinary install-time fixup, without
                # installing QEMU's unrelated tools or firmware architectures.
                # Remove only its exact temporary library path; the final audit
                # still refuses every other non-relative path.
                self.run([sys.executable, '-B', '-c',
                          'import sys; sys.path.insert(0, sys.argv[1]); '
                          'from mesonbuild.scripts.depfixer import fix_rpath; '
                          'fix_rpath(sys.argv[2], {sys.argv[3].encode()}, b"", sys.argv[2], {})',
                          self.work / 'meson', prefix / 'bin' / name, self.stage / 'lib'])
        copy_contained(self.stage / 'bin/xorriso', prefix / 'bin/xorriso', self.stage)
        queue = list((prefix / 'bin').iterdir())
        imports = {}
        while queue:
            binary = queue.pop(0)
            if self.args.target.startswith('linux-'):
                info = elf_commands(self.run(['readelf', '-h', '-l', '-d', '-V', binary]))
                needed = [n for n in info['imports'] if n not in LINUX_SYSTEM and not n.startswith('ld-linux-')]
            else:
                info = macho_commands(self.run(['otool', '-l', binary]))
                needed = [n for n in info['imports'] if not n.startswith(('/usr/lib/', '/System/Library/'))]
            imports[binary] = needed
            for name in needed:
                basename = (mac_library_name(name, self.stage) if self.args.target.startswith('darwin-')
                            else Path(name).name)
                source = self.stage / 'lib' / basename
                destination = prefix / 'lib' / basename
                if not destination.exists():
                    copy_contained(source, destination, self.stage)
                    queue.append(destination)
        if self.args.target.startswith('darwin-'):
            for binary, needed in imports.items():
                for name in needed:
                    relative = '@loader_path/' + ('../lib/' if binary.parent.name == 'bin' else '') + Path(name).name
                    self.run(['install_name_tool', '-change', name, relative, binary])
                if binary.parent.name == 'lib':
                    self.run(['install_name_tool', '-id', '@rpath/' + binary.name, binary])
                info = macho_commands(self.run(['otool', '-l', binary]))
                for path in info['rpaths']:
                    if path.startswith(str(self.work)):
                        self.run(['install_name_tool', '-delete_rpath', path, binary])
        firmware = prefix / 'share/qemu'
        firmware.mkdir(parents=True)
        for name in self.selection['firmware'][architecture]:
            source = self.sources['qemu'] / 'pc-bios' / name
            if source.is_file():
                copy_contained(source, firmware / name, self.sources['qemu'])
            else:
                (firmware / name).write_bytes(bz2.decompress(source.with_suffix(source.suffix + '.bz2').read_bytes()))
        keymaps = self.selection.get('keymaps') or []
        if keymaps:
            keymap_dir = firmware / 'keymaps'
            keymap_dir.mkdir(parents=True)
            for name in keymaps:
                if PurePosixPath(name).name != name or name in ('', '.', '..') or '\\' in name:
                    raise ValueError('Invalid QEMU keymap name: ' + str(name))
                copy_contained(self.sources['qemu'] / 'pc-bios/keymaps' / name,
                               keymap_dir / name, self.sources['qemu'])
        for row in self.selection['sources']:
            if self.args.target.split('-')[0] not in row['platforms']:
                continue
            for license_path in row['licenses']:
                copy_contained(self.sources[row['name']] / license_path,
                               prefix / 'share/licenses' / row['name'] / license_path, self.sources[row['name']])
        license_root = prefix / 'share/licenses'
        (license_root / 'sources.json').write_bytes(SELECTION.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True, choices=[t for family in TARGETS.values() for t in family.values()]
                        + ['windows-aarch64', 'windows-x86_64'])
    parser.add_argument('--cache', type=Path, required=True, help='Retained checksum-verified official source archives')
    parser.add_argument('--sources', type=Path, required=True, help='Verified extracted source roots')
    parser.add_argument('--work', type=Path, required=True, help='Owned build directory; retains original logs')
    parser.add_argument('--prefix', type=Path, required=True, help='New payload/runtime/sandbox directory')
    parser.add_argument('--receipt', type=Path, required=True, help='New receipt outside the prefix')
    parser.add_argument('--jobs', type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument('--macos-deployment-target')
    parser.add_argument('--application-distributions', type=Path, help='Original app wheel; prepare only its exact engine selection')
    parser.add_argument('--application-source', help='Exact original application commit')
    parser.add_argument('--preparation-receipt', type=Path, help='New finite original-selection/acquisition receipt')
    args = parser.parse_args()
    if args.jobs < 1 or args.jobs > 64:
        parser.error('--jobs must be between 1 and 64')
    preparation = (args.application_distributions, args.application_source, args.preparation_receipt)
    if any(value is not None for value in preparation):
        if any(value is None for value in preparation):
            parser.error('Application preparation requires distributions, source and preparation receipt together')
        if not prepare_application(args):
            return
    producer = Producer(args)
    try:
        producer.build()
    except BaseException as error:
        producer.record['status'] = 'failed'
        producer.record['failure'] = {'type': type(error).__name__, 'message': str(error)}
        producer.save()
        raise


if __name__ == '__main__':
    main()
