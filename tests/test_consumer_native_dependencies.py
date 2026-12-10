import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
from consumer_native_dependencies import audit_linux_engines, audit_macos, commands, prepare_macos


def load(name):
    return f'Load command 0\n          cmd LC_LOAD_DYLIB\n      cmdsize 80\n         name {name} (offset 24)\n'


def rpath(name):
    return f'Load command 1\n          cmd LC_RPATH\n      cmdsize 40\n         path {name} (offset 12)\n'


def files(tmp_path):
    root = tmp_path / 'payload'
    python = root / 'python/bin/python3.13'
    library = root / 'python/lib/libpython3.13.dylib'
    extension = root / 'python/lib/python3.13/site-packages/demo/module.so'
    for path in (python, library, extension):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex('cffaedfe') + b'fixture')
    outputs = {python: load('@rpath/libpython3.13.dylib') + rpath('@executable_path/../lib'),
               library: load('/usr/lib/libSystem.B.dylib'),
               extension: load('@rpath/libpython3.13.dylib')}
    return root, python, library, extension, outputs


def test_macos_native_libraries_resolve_only_within_movable_payload_or_system(tmp_path):
    root, python, library, extension, outputs = files(tmp_path)
    def inspect(command, **kwargs):
        assert command[:4] == ['/usr/bin/otool', '-arch', 'arm64', '-l']
        return outputs[Path(command[-1])]
    value = audit_macos(root, python=python, target='darwin-aarch64', inspect=inspect)
    assert len(value['files']) == 3
    assert value['runtimeDynamicLoadsQualified'] is False
    assert value['files'][-1]['imports'][0]['path'] == 'python/lib/libpython3.13.dylib'


@pytest.mark.parametrize('dependency', ['/opt/homebrew/lib/libssl.3.dylib', '/usr/local/opt/openssl/lib/libssl.3.dylib',
                                       '@loader_path/missing.dylib', '@rpath/missing.dylib', '@loader_path/../../../../../../outside.dylib'])
def test_runner_only_or_missing_library_blocks_sealing(tmp_path, dependency):
    root, python, library, extension, outputs = files(tmp_path)
    outputs[extension] = load(dependency)
    with pytest.raises(ValueError):
        audit_macos(root, python=python, target='darwin-x86_64', inspect=lambda command, **kwargs: outputs[Path(command[-1])])


def test_macho_install_name_is_not_mistaken_for_an_import():
    value = commands('cmd LC_ID_DYLIB\nname /builder/path/libself.dylib (offset 24)\n' + load('/usr/lib/libSystem.B.dylib'))
    assert value['imports'] == ['/usr/lib/libSystem.B.dylib']
    with pytest.raises(ValueError):
        commands('not a Mach-O file')


def test_stale_distributor_rpath_is_removed_before_strict_audit(tmp_path):
    root, python, library, extension, outputs = files(tmp_path)
    stale = '/Users/runner/work/Pillow/Pillow/build/deps/darwin/lib'
    outputs[extension] = load('/usr/lib/libSystem.B.dylib') + rpath(stale)
    def run(command, **kwargs):
        assert command == ['/usr/bin/install_name_tool', '-delete_rpath', stale, str(extension)]
        outputs[extension] = load('/usr/lib/libSystem.B.dylib')
        extension.write_bytes(extension.read_bytes() + b'load-command-changed')
    result = prepare_macos(root, python=python, target='darwin-aarch64', run=run,
                           inspect=lambda command, **kwargs: outputs[Path(command[-1])])
    row = result['relocation'][0]
    assert row['removedRpaths'] == [stale]
    assert row['beforeSha256'] != row['sha256']
    assert result['files'][-1]['imports'][0]['kind'] == 'macos-system'


def test_removing_external_rpath_never_masks_a_real_missing_dependency(tmp_path):
    root, python, library, extension, outputs = files(tmp_path)
    outputs[extension] = load('@rpath/libssl.3.dylib') + rpath('/opt/homebrew/lib')
    def run(command, **kwargs):
        outputs[extension] = load('@rpath/libssl.3.dylib')
    with pytest.raises(ValueError, match='not resolved inside'):
        prepare_macos(root, python=python, target='darwin-aarch64', run=run,
                      inspect=lambda command, **kwargs: outputs[Path(command[-1])])


def engine_files(root, outputs):
    base = root / 'runtime/sandbox'
    for name in ('bin/qemu-system-aarch64', 'bin/qemu-img', 'bin/xorriso', 'lib/libglib.dylib'):
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex('cffaedfe') + b'engine')
        outputs[path] = (load('@rpath/libglib.dylib') + rpath('@executable_path/../lib')
                         if name.startswith('bin/') else load('/usr/lib/libSystem.B.dylib'))
    return base


def test_engine_audit_uses_each_executable_loader_root(tmp_path):
    root, python, _, _, outputs = files(tmp_path)
    base = engine_files(root, outputs)
    value = audit_macos(root, python=python, target='darwin-aarch64',
                        inspect=lambda command, **kwargs: outputs[Path(command[-1])])
    rows = [row for row in value['files'] if 'executable' in row]
    assert len(rows) == 6
    assert {row['executable'] for row in rows} == {
        'runtime/sandbox/bin/' + name for name in ('qemu-system-aarch64', 'qemu-img', 'xorriso')}
    assert all(entry.get('path', '').startswith('runtime/sandbox/') for row in rows
               for entry in row['imports'] if entry['kind'] == 'payload')


def test_engine_cannot_borrow_pythons_library_paths(tmp_path):
    root, python, _, _, outputs = files(tmp_path)
    base = engine_files(root, outputs)
    outputs[base / 'bin/qemu-img'] = load('@rpath/libpython3.13.dylib')
    with pytest.raises(ValueError, match='not resolved inside'):
        audit_macos(root, python=python, target='darwin-aarch64',
                    inspect=lambda command, **kwargs: outputs[Path(command[-1])])


def test_linux_engine_requires_captured_non_system_libraries(tmp_path):
    root = tmp_path / 'payload'
    binary = root / 'runtime/sandbox/bin/qemu-img'
    library = root / 'runtime/sandbox/lib/libglib.so.0'
    for path in (binary, library):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\x7fELFfixture')
    outputs = {
        binary: 'Machine: AArch64\n(NEEDED) Shared library: [libglib.so.0]\n'
                '(RUNPATH) Library runpath: [$ORIGIN/../lib]\n'
                '[Requesting program interpreter: /lib/ld-linux-aarch64.so.1]\n',
        library: 'Machine: AArch64\n(NEEDED) Shared library: [libc.so.6]\nGLIBC_2.17\n',
    }
    read = lambda command, **kwargs: outputs[Path(command[-1])]
    result = audit_linux_engines(root, target='linux-aarch64', inspect=read)
    assert result['files'][0]['imports'][0]['path'] == 'runtime/sandbox/lib/libglib.so.0'
    assert result['files'][1]['glibcVersions'] == ['2.17']
    library.unlink()
    with pytest.raises(ValueError, match='not captured'):
        audit_linux_engines(root, target='linux-aarch64', inspect=read)


@pytest.mark.parametrize('path', ['/opt/builder/lib', '', '$ORIGIN/../../../../outside'])
def test_linux_engine_rejects_ambient_library_paths(tmp_path, path):
    root = tmp_path / 'payload'
    binary = root / 'runtime/sandbox/bin/qemu-img'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'\x7fELFfixture')
    text = f'Machine: AArch64\n(RUNPATH) Library runpath: [{path}]\n'
    with pytest.raises(ValueError):
        audit_linux_engines(root, target='linux-aarch64', inspect=lambda *a, **kw: text)


@pytest.mark.skipif(sys.platform != 'linux', reason='Actual ELF compiler and loader check')
def test_linux_engine_closure_survives_relocation(tmp_path):
    import platform
    import shutil
    import subprocess
    if not shutil.which('cc') or not shutil.which('readelf'):
        pytest.skip('Native C compiler/readelf unavailable')
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'library.c').write_text('int answer(void) { return 42; }\n')
    (source / 'main.c').write_text('int answer(void); int main(void) { return answer() == 42 ? 0 : 1; }\n')
    root = tmp_path / 'payload'
    prefix = root / 'runtime/sandbox'
    (prefix / 'bin').mkdir(parents=True)
    (prefix / 'lib').mkdir()
    subprocess.run(['cc', '-shared', '-fPIC', '-Wl,-soname,libfixture.so',
                    str(source / 'library.c'), '-o', str(prefix / 'lib/libfixture.so')], check=True)
    subprocess.run(['cc', str(source / 'main.c'), '-L' + str(prefix / 'lib'), '-lfixture',
                    '-Wl,-rpath,$ORIGIN/../lib', '-o', str(prefix / 'bin/qemu-img')], check=True)
    target = 'linux-' + platform.machine()
    original = audit_linux_engines(root, target=target)
    moved = tmp_path / 'moved'
    root.rename(moved)
    assert audit_linux_engines(moved, target=target) == original
    subprocess.run([str(moved / 'runtime/sandbox/bin/qemu-img')], check=True, env={'PATH': '/usr/bin:/bin'})
