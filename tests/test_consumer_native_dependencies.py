import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
from consumer_native_dependencies import audit_macos, commands, prepare_macos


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
