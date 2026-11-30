"""Native producer proof stays bound to the exact sealed standalone payload."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import shutil
import zipfile

import pytest

from amplifier_web.app_component_graph import digest
from test_windows_packaged_host import payload
from test_windows_consumer_scan import compiler_fixture, clean_scan

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import windows_consumer_release as release
from windows_bootstrap_native import consumer_plan, sources


@pytest.fixture
def built(tmp_path):
    version, revision = '1.2.3', 'a' * 40
    folder = tmp_path / 'host'
    delivery = payload(folder, version, revision)
    archive = tmp_path / f'amplifier-unified-{version}-windows-x86_64.zip'
    with zipfile.ZipFile(archive, 'w') as package:
        for path in sorted(folder.rglob('*')):
            if path.is_file():
                package.write(path, path.relative_to(folder).as_posix())
    delivery['sha256'] = release.sha(archive)
    directory = tmp_path / 'native'
    directory.mkdir()
    command = directory / 'amplifier-unified.exe'
    command.write_bytes(b'MZfixture compiled command')
    command_input = release.stage_command_source(SCRIPTS, directory)
    plan = dict(schema=2, kind='windows-consumer-packaged', source=revision, version=version,
                delivery=delivery, bytes=archive.stat().st_size)
    (directory / release.PLAN).write_bytes(consumer_plan(plan))
    executable = directory / release.names(version)
    executable.write_bytes(b'MZfixture setup')
    (directory / release.STABLE).write_bytes(executable.read_bytes())
    graph = [dict(name='amplifier-unified', version=version,
                  url='https://github.com/microsoft/amplifier-unified', revision=revision)]
    flags = ('ok', 'isolated', 'packageInEnvironment', 'frontendPresent', 'loginAvailable', 'workerImportsAvailable')
    qualification = dict(probe={**dict.fromkeys(flags, True), 'version': version, 'stage': 'complete'},
                         componentGraph=graph, componentDigest=digest(graph), extras=[])
    inputs = sources(SCRIPTS, consumer=plan, command=command.read_bytes())
    report = dict(schema=2, kind=plan['kind'], source=revision, version=version,
                  archiveSha256=delivery['sha256'], manifestSha256=delivery['manifestSha256'],
                  planSha256=release.sha(directory / release.PLAN),
                  commandSourceSha256=release.sha(command_input),
                  commandSha256=release.sha(command), qualification=qualification, compiler=compiler_fixture(),
                  exe=dict(name=executable.name, bytes=executable.stat().st_size, sha256=release.sha(executable)),
                  buildInputs={name: dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()) for name, raw in inputs.items()},
                  installedPayloadVerified=True, signed=False, publicAcceptance=False)
    def save():
        (directory / release.REPORT).write_text(json.dumps(report))
        paths = [executable, directory / release.STABLE, directory / release.PLAN, directory / release.REPORT]
        (directory / release.SUMS).write_text(''.join(f'{release.sha(path)}  {path.name}\n' for path in paths))
    save()
    clean_scan(directory, archive)
    def verify():
        return release.verify_packaged(directory, archive, revision, version,
            archive_sha256=delivery['sha256'], manifest_sha256=delivery['manifestSha256'])
    return directory, archive, report, save, verify


def test_native_producer_verifies_real_archive_without_running_or_downloading(built, monkeypatch):
    directory, _, _, _, verify = built
    monkeypatch.setattr(release.subprocess, 'run', lambda *a, **kw: pytest.fail('verification must not execute'))
    assert [p.name for p in verify()] == [release.names('1.2.3'), release.STABLE, release.PLAN, release.REPORT, release.SUMS]


@pytest.mark.parametrize('changed', [None, 'command', 'installer'])
def test_current_on_demand_policy_retains_exact_historical_compiler_inputs(built, tmp_path, changed):
    directory, archive, report, _, _ = built
    retained = tmp_path / 'retained-scripts'
    retained.mkdir()
    for name in ('install.ps1', 'windows_private_git.py', 'windows_bootstrap_native.cs', 'windows_consumer_command.cs',
                 'windows_bootstrap_capsule.py'):
        shutil.copyfile(SCRIPTS / name, retained / name)
    # On-demand scan evidence is valid with unchanged real-time policy False.
    # The observation is still required, and no OS settings are modified here.
    receipt = directory / 'windows-defender-scan.json'
    value = json.loads(receipt.read_bytes())
    value['before']['realTimeProtectionEnabled'] = False
    value['after']['realTimeProtectionEnabled'] = False
    receipt.write_text(json.dumps(value))
    if changed:
        path = retained / ('windows_consumer_command.cs' if changed == 'command' else 'windows_bootstrap_native.cs')
        path.write_bytes(path.read_bytes() + b'// changed retained input\n')
    def verify():
        return release.verify_packaged(directory, archive, report['source'], report['version'],
            archive_sha256=report['archiveSha256'], manifest_sha256=report['manifestSha256'], script_dir=retained)
    if changed:
        with pytest.raises(ValueError, match='command differs|compiler inputs changed'):
            verify()
    else:
        assert verify()


@pytest.mark.parametrize('changed', [False, True])
def test_normal_publisher_requires_packaged_setup_for_a_complete_windows_host(built, changed):
    directory, archive, report, save, _ = built
    shutil.copyfile(archive, directory / archive.name)
    selection = dict(schemaVersion=1, version='1.2.3', source='a' * 40, hosts=[dict(
        target='windows-x86_64', archive=archive.name, sha256=report['archiveSha256'],
        manifestSha256=report['manifestSha256'])])
    (directory / 'complete-hosts.json').write_text(json.dumps(selection))
    spec = importlib.util.spec_from_file_location('packaged_release_owner', SCRIPTS / 'release.py')
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    if changed:
        # The original complete payload cannot bless another setup build.
        report['archiveSha256'] = 'b' * 64
        save()
        with pytest.raises(ValueError, match='Release command failed'):
            owner.consumer_assets(SCRIPTS.parent, directory, '1.2.3', 'a' * 40)
    else:
        # There is deliberately no wheel here: taking the legacy verifier would
        # fail, and the actual native receipt verifier must accept these bytes.
        files = owner.consumer_assets(SCRIPTS.parent, directory, '1.2.3', 'a' * 40)
        assert [path.name for path in files] == [release.names('1.2.3'), release.STABLE,
                                               release.PLAN, release.REPORT, release.SUMS]


def test_verification_canonicalizes_temporary_parent_before_extracting(built, tmp_path, monkeypatch):
    # Models a Windows short account spelling without weakening stage_archive.
    canonical = tmp_path / 'canonical-temp'
    canonical.mkdir()
    alias = tmp_path / 'temp-alias'
    try:
        alias.symlink_to(canonical, target_is_directory=True)
    except OSError:
        pytest.skip('Creating a path alias is not available on this test account.')
    monkeypatch.setattr(release.tempfile, 'gettempdir', lambda: str(alias))
    built[-1]()
    assert not list(canonical.iterdir())


@pytest.mark.parametrize('change', ['archive', 'manifest', 'probe', 'features', 'graph', 'compiler', 'command', 'command-source', 'setup', 'stable', 'claim'])
def test_changed_native_build_is_rejected_even_with_regenerated_checksums(built, change):
    directory, archive, report, save, verify = built
    if change == 'archive': archive.write_bytes(archive.read_bytes() + b'changed')
    elif change == 'manifest': report['manifestSha256'] = '0' * 64
    elif change == 'probe': report['qualification']['probe']['workerImportsAvailable'] = False
    elif change == 'features': report['qualification']['extras'] = ['unexpected']
    elif change == 'graph': report['qualification']['componentGraph'][0]['revision'] = 'b' * 40
    elif change == 'compiler': report['buildInputs'] = {}
    elif change == 'command': (directory / 'amplifier-unified.exe').write_bytes(b'MZchanged')
    elif change == 'command-source':
        source = directory / release.COMMAND_SOURCE
        source.write_bytes(source.read_bytes() + b'// changed compiler input\n')
        report['commandSourceSha256'] = release.sha(source)
    elif change == 'setup': (directory / report['exe']['name']).write_bytes(b'MZchanged')
    elif change == 'stable': (directory / release.STABLE).write_bytes(b'MZchanged')
    elif change == 'claim': report['publicAcceptance'] = True
    save()
    with pytest.raises(ValueError):
        verify()


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
def test_staged_command_compiler_input_is_canonical_utf8_lf(tmp_path, newline):
    source, output = tmp_path / 'scripts', tmp_path / 'output'
    source.mkdir()
    output.mkdir()
    canonical = '// café\nclass C { }\n'.encode('utf-8')
    (source / 'windows_consumer_command.cs').write_bytes(canonical.replace(b'\n', newline))
    staged = release.stage_command_source(source, output)
    assert staged.read_bytes() == canonical
    assert release.sha(staged) == hashlib.sha256(canonical).hexdigest()


def test_selected_crlf_checkout_verifies_original_canonical_input(built, tmp_path, monkeypatch):
    # Retain all selected source contents, changing only Git checkout newlines.
    selected = tmp_path / 'selected-scripts'
    shutil.copytree(SCRIPTS, selected)
    source = selected / 'windows_consumer_command.cs'
    source.write_bytes(source.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))
    monkeypatch.setattr(release, '__file__', str(selected / 'windows_consumer_release.py'))
    built[-1]()
    source.write_bytes(source.read_bytes() + b'// different selected source\r\n')
    with pytest.raises(ValueError, match='native command'):
        built[-1]()
