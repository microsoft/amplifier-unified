"""No guessed source, producer runtime fallback, or unverified exported bytes."""
import json
from pathlib import Path
import sys
import socket
from types import SimpleNamespace
import tomllib
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import windows_dependency_delivery as delivery
from build_consumer_candidate import collector_project
from collect_consumer_inputs import source_parts


def test_exact_wheel_runtime_replaces_producer_declaration(tmp_path):
    path = tmp_path / 'selected.whl'
    text = ('[project]\nname="exact-worker"\nversion="0"\nrequires-python=">=3.13"\n'
            'dependencies=["selected-only==9"]\n[tool.uv]\nsources={}\n')
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('amplifier_web/runtime_deps/pyproject.toml', text)
    raw = delivery.wheel_runtime(path)
    result = tomllib.loads(collector_project(SimpleNamespace(path=path),
        [{'name': 'selected-only', 'version': '9'}], runtime_manifest=raw))
    assert result['project']['dependencies'] == ['selected-only==9', 'amplifier-unified @ ' + path.as_uri()]
    assert 'amplifier-bundle-ui-use' not in str(result)


def test_build_parser_needs_no_consumer_module(monkeypatch):
    monkeypatch.setitem(sys.modules, 'amplifier_web.consumer_runtime', None)
    uri = 'git+https://github.com/microsoft/example@main#subdirectory=modules/context'
    assert source_parts(uri) == (uri.split('#')[0], 'https://github.com/microsoft/example', 'main', 'modules/context')


@pytest.mark.parametrize('uri', [
    'git+http://github.com/microsoft/example',
    'git+https://secret@github.com/microsoft/example',
    'git+https://github.com/microsoft/example?token=secret',
    'git+https://github.com/microsoft/example@',
    'git+https://github.com/microsoft/example#subdirectory=../outside',
    'git+https://github.com/microsoft/example#subdirectory=%2foutside',
    'git+https://github.com/microsoft/example#subdirectory=C:%5csecret',
    'git+https://github.com/microsoft/example#other=x',
])
def test_bad_source_refused(uri):
    with pytest.raises(ValueError):
        source_parts(uri)


def test_accepted_components_must_match_collection_and_seed(tmp_path):
    a, b = 'a' * 40, 'b' * 40
    collection = {'authored_sources': [
        {'uri': 'git+https://github.com/microsoft/amplifier-bundle-context-managed@main', 'revision': a}]}
    lock = tmp_path / 'uv.lock'
    lock.write_text('[[package]]\nname="amplifier-module-loop-streaming"\nversion="1"\n'
                    'source={git="https://github.com/microsoft/amplifier-module-loop-streaming?rev=main#' + b + '"}\n')
    expected = delivery.require_components(collection, lock, context_source=a, streaming_source=b)
    assert expected['amplifier-bundle-context-managed'] == a
    with pytest.raises(ValueError, match='accepted selection'):
        delivery.require_components(collection, lock, context_source=b, streaming_source=b)
    collection['authored_sources'].append({**collection['authored_sources'][0], 'revision': b})
    with pytest.raises(ValueError, match='accepted selection'):
        delivery.require_components(collection, lock, context_source=a, streaming_source=b)


def test_installed_worker_must_have_actual_git_provenance():
    expected = {'amplifier-bundle-context-managed': 'a' * 40}
    row = {'name': 'amplifier-module-context-managed', 'direct_url': {
        'url': 'https://github.com/microsoft/amplifier-bundle-context-managed',
        'vcs_info': {'commit_id': 'a' * 40}}}
    delivery.installed_components([row], expected)
    with pytest.raises(ValueError):
        delivery.installed_components([{'name': row['name']}], expected)
    row['direct_url']['vcs_info']['commit_id'] = 'b' * 40
    with pytest.raises(ValueError):
        delivery.installed_components([row], expected)


def test_backend_inputs_are_original_selected_source_files(tmp_path):
    checkout = tmp_path / 'source'
    package = checkout / 'modules/context'
    package.mkdir(parents=True)
    (package / 'pyproject.toml').write_text('[build-system]\nrequires=["hatchling>=1.27", "plugin==2"]\n')
    row = {'uri': 'git+https://github.com/microsoft/example@main', 'revision': 'a' * 40,
           'checkout': str(checkout), 'packages': [{'path': 'modules/context'}]}
    (tmp_path / 'runtime-sources.json').write_text(json.dumps({'sources': [row]}))
    requirements, evidence = delivery.backend_requirements(tmp_path)
    assert requirements == ['hatchling>=1.27', 'plugin==2']
    assert evidence[0]['sha256'] == delivery.digest(package / 'pyproject.toml')
    row['packages'][0]['path'] = '../../outside'
    (tmp_path / 'runtime-sources.json').write_text(json.dumps({'sources': [row]}))
    with pytest.raises(ValueError, match='escaped'):
        delivery.backend_requirements(tmp_path)


def test_export_verification_rejects_changed_and_extra_bytes(tmp_path):
    item = tmp_path / 'dependency.whl'
    item.write_bytes(b'original')
    original = {item.name: delivery.digest(item)}
    delivery.verify_inputs(tmp_path, original)
    item.write_bytes(b'changed')
    with pytest.raises(ValueError):
        delivery.verify_inputs(tmp_path, original)
    item.write_bytes(b'original')
    (tmp_path / 'extra.whl').write_bytes(b'extra')
    with pytest.raises(ValueError):
        delivery.verify_inputs(tmp_path, original)


def test_guard_restore_never_overwrites_another_edit(tmp_path, monkeypatch):
    path = tmp_path / 'hosts'
    path.write_bytes(b'another edit')
    monkeypatch.setattr(delivery, 'run', lambda *a, **k: pytest.fail('must not run'))
    with pytest.raises(ValueError, match='concurrently'):
        delivery.restore_guard((path, b'before', b'ours'), tmp_path)
    assert path.read_bytes() == b'another edit'


def test_positive_counter_control_then_rejects_installation_attempt():
    counter = delivery.DeniedConnections(port=0)
    try:
        address = counter.sockets[0].getsockname()
        for _ in delivery.PACKAGES:
            with socket.create_connection(address, timeout=2) as connection:
                assert connection.recv(1) == b''
        counter.prove_unused()
        counter.phase = 'installation'
        with socket.create_connection(address, timeout=2) as connection:
            assert connection.recv(1) == b''
        with pytest.raises(ValueError, match='zero installation requests'):
            counter.prove_unused()
    finally:
        counter.close()
    assert all(not t.is_alive() for t in counter.threads)


def test_guard_flush_failure_restores_original_bytes(tmp_path, monkeypatch):
    path = tmp_path / 'System32/drivers/etc/hosts'
    path.parent.mkdir(parents=True)
    original = b'127.0.0.1 localhost\r\n# existing\r\n'
    path.write_bytes(original)
    monkeypatch.setenv('SystemRoot', str(tmp_path))
    calls = []
    def flush(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OSError('initial flush failed')
    monkeypatch.setattr(delivery, 'run', flush)
    with pytest.raises(OSError, match='initial flush'):
        delivery.package_guard(tmp_path)
    assert path.read_bytes() == original
    assert json.loads((tmp_path / 'package-domain-cleanup.json').read_text())['restored'] is True


def test_actual_update_probe_frame_is_parsed(tmp_path, monkeypatch):
    import subprocess
    from amplifier_web.update_diagnostics import PROBE_PREFIX
    facts = {'ok': True, 'version': '0.137.1', 'stage': 'complete', 'workerImportsAvailable': True}
    raw = ('startup diagnostic\n' + PROBE_PREFIX + json.dumps(facts) + '\n').encode()
    # Generate the actual protocol frame through a real subprocess, then
    # exercise the same retained-response/parser seam as the native candidate.
    process = subprocess.run([sys.executable, '-c', 'import sys;sys.stdout.buffer.write(' + repr(raw) + ')'], capture_output=True, check=True)
    calls = []
    def probe(command, **kwargs):
        calls.append(command)
        return process
    monkeypatch.setattr(delivery.subprocess, 'run', probe)
    assert delivery.probe_candidate(Path('candidate-python'), tmp_path, version='0.137.1', env={}) == facts
    assert calls[0][-1] == 'from amplifier_web.app_updates import PROBE;exec(PROBE)'
    assert json.loads((tmp_path/'ordinary-app-capabilities-raw.json').read_text())['stdout'] == raw.decode()


@pytest.mark.parametrize('raw,code', [
    (b'AMPLIFIER_UPDATE_PROBE={"ok":false,"version":"0.137.1","stage":"assets"}\n', 1),
    (b'{"ok":true,"version":"0.137.1"}\n', 0),
    (b'AMPLIFIER_UPDATE_PROBE={"ok":true,"version":"0.137.0"}\n', 0),
    (b'AMPLIFIER_UPDATE_PROBE={"ok":false,"version":"0.137.1"}\n', 0),
    (b'x' * 65537, 0),
])
def test_bad_or_missing_probe_frame_refuses_and_retains_original(tmp_path, monkeypatch, raw, code):
    monkeypatch.setattr(delivery.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=raw, stderr=b'bounded failure', returncode=code))
    with pytest.raises(ValueError):
        delivery.probe_candidate(Path('candidate-python'), tmp_path, version='0.137.1', env={})
    evidence = json.loads((tmp_path/'ordinary-app-capabilities-raw.json').read_text())
    assert evidence['stdoutBytes'] == len(raw)
    assert len(evidence['stdout']) <= 65536
    assert evidence['exitCode'] == code
    assert evidence['truncated'] == (len(raw) > 65536)


def resolver_lock(tmp_path, packages):
    path = tmp_path / 'uv.lock'
    text = ''
    for name, raw, marker in packages:
        import hashlib
        text += ('[[package]]\nname=' + json.dumps(name) + '\nversion="1.0"\n'
                 'source={registry="https://pypi.org/simple"}\n'
                 'resolution-markers=[' + json.dumps(marker) + ']\n'
                 'wheels=[{url="https://files.pythonhosted.org/' + name + '-1.0-py3-none-any.whl",hash="sha256:'
                 + hashlib.sha256(raw).hexdigest() + '"}]\n')
    text += '[[package]]\nname="source"\nversion="1"\nsource={git="https://github.com/microsoft/source#' + 'a'*40 + '"}\n'
    path.write_text(text)
    return path


def test_resolver_export_retains_every_locked_marker_branch(tmp_path, monkeypatch):
    import io
    import materialize_consumer_inputs
    packages = [('present', b'original present', "sys_platform == 'win32'"),
                ('other_impl', b'original other impl', "platform_python_implementation != 'CPython'"),
                ('other_platform', b'original other platform', "sys_platform == 'emscripten'")]
    lock = resolver_lock(tmp_path, packages)
    destination = tmp_path / 'wheels'; destination.mkdir()
    (destination/'present-1.0-py3-none-any.whl').write_bytes(packages[0][1])
    downloads = []
    def original(url, **kwargs):
        downloads.append(url)
        name = url.rsplit('/', 1)[-1].split('-')[0]
        return io.BytesIO(next(raw for key, raw, _marker in packages if key == name))
    monkeypatch.setattr(materialize_consumer_inputs, 'urlopen', original)
    result = delivery.locked_resolver_wheels(lock, destination)
    assert [r['name'] for r in result['wheels']] == [p[0] for p in packages]
    assert [r['alreadyMaterialized'] for r in result['wheels']] == [True, False, False]
    assert len(downloads) == 2
    assert all((destination/(name+'-1.0-py3-none-any.whl')).read_bytes() == raw for name, raw, _ in packages)
    assert result['lockSha256'] == delivery.digest(lock)


@pytest.mark.parametrize('existing', [True, False])
def test_resolver_export_rejects_changed_original_bytes(tmp_path, monkeypatch, existing):
    import io
    import materialize_consumer_inputs
    lock = resolver_lock(tmp_path, [('example', b'original', "sys_platform == 'win32'")])
    destination = tmp_path / 'wheels'; destination.mkdir()
    target = destination/'example-1.0-py3-none-any.whl'
    if existing:
        target.write_bytes(b'changed')
    monkeypatch.setattr(materialize_consumer_inputs, 'urlopen', lambda *a, **k: io.BytesIO(b'changed'))
    with pytest.raises(ValueError, match='differs from'):
        delivery.locked_resolver_wheels(lock, destination)
    assert target.read_bytes() == b'changed' if existing else not target.exists()


def test_worker_qualification_carries_prior_registry_lock_without_mutating_export(tmp_path):
    exported = tmp_path / 'delivery'; exported.mkdir()
    lock = resolver_lock(exported, [('example', b'original', "sys_platform == 'win32'")])
    declaration = b'[project]\nname="worker"\nversion="1"\ndependencies=["example"]\n'
    (exported/'worker-project.toml').write_bytes(declaration)
    original = lock.read_bytes()
    candidate = tmp_path/'candidate'
    delivery.prepare_worker_project(exported, candidate)
    assert (candidate/'pyproject.toml').read_bytes() == declaration
    assert (candidate/'uv.lock').read_bytes() == original
    assert b'https://pypi.org/simple' in original
    (candidate/'uv.lock').write_bytes(b'local resolution result')
    assert lock.read_bytes() == original
    with pytest.raises(FileExistsError):
        delivery.prepare_worker_project(exported, candidate)
