"""Complete-payload transaction regressions; Windows transport has separate CI."""
from contextlib import contextmanager
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import application_generations as generations, consumer_updates as updates
from amplifier_web import windows_consumer_payload as native
from amplifier_web import windows_launcher_refresh as refresh, windows_service as service
from amplifier_web.consumer_runtime import load_runtime


@pytest.fixture
def native_fixture():
    path = Path(__file__).parent / 'fixtures/windows_packaged_host_native.py'
    spec = importlib.util.spec_from_file_location('packaged_host_phase_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def private_health():
    return {'ok': True, 'responding': True, 'probeAttempted': True, 'processVerified': True,
            'service': 'running', 'pid': 1234, 'created': '134405400886157243',
            'url': 'https://127.0.0.1:38148', 'publicUrlsVerified': False}


@pytest.mark.parametrize('source', ['a' * 40, 'b' * 40])
def test_baseline_and_candidate_health_use_the_installed_command(
        native_fixture, private_health, monkeypatch, tmp_path, source):
    monkeypatch.setattr(native, 'read', lambda root: {'revision': source})
    calls = []
    def status(argv, **options):
        calls.append((argv, options))
        return json.dumps(private_health)
    monkeypatch.setattr(native_fixture, 'call', status)
    proof = native_fixture.installed_health(tmp_path, candidate_source=source)
    assert calls == [([tmp_path / 'bin/amplifier-unified.exe', 'service', 'status', '--wait', '60', '--json'],
                      {'cwd': tmp_path})]
    assert proof['status'] == 'passed' and proof['source'] == source and proof['pid'] == 1234
    assert proof['probeAttempted'] is True and proof['processVerified'] is True
    assert proof['publicUrlsVerified'] is False and proof['trustImported'] is False and proof['browserAcceptance'] is False


@pytest.mark.parametrize(('key', 'value'), [
    ('ok', False), ('responding', False), ('probeAttempted', False), ('processVerified', False),
    ('processVerified', 'true'), ('service', 'stopped'), ('url', 'http://127.0.0.1:38148'),
    ('pid', 0), ('pid', True), ('created', None),
])
def test_health_proof_requires_the_full_private_process_and_https_result(native_fixture, private_health, key, value):
    with pytest.raises(AssertionError):
        native_fixture.health_evidence(private_health | {key: value}, source='b' * 40)


def test_candidate_health_refuses_a_still_installed_baseline(native_fixture, monkeypatch, tmp_path):
    monkeypatch.setattr(native, 'read', lambda root: {'revision': 'a' * 40})
    monkeypatch.setattr(native_fixture, 'call', lambda *args, **kwargs: pytest.fail('Wrong source must not probe'))
    with pytest.raises(AssertionError):
        native_fixture.installed_health(tmp_path, candidate_source='b' * 40)


def test_installed_health_does_not_hide_a_failed_command(native_fixture, monkeypatch, tmp_path):
    monkeypatch.setattr(native, 'read', lambda root: {'revision': 'b' * 40})
    def failed(*args, **kwargs):
        raise RuntimeError('installed command failed')
    monkeypatch.setattr(native_fixture, 'call', failed)
    with pytest.raises(RuntimeError, match='installed command failed'):
        native_fixture.installed_health(tmp_path, candidate_source='b' * 40)


@pytest.mark.parametrize('delayed', [False, True])
def test_staged_candidate_health_preserves_first_observation_without_restarting(
        native_fixture, private_health, monkeypatch, tmp_path, delayed):
    subject = native_fixture.load('staged_candidate_health_fixture',
                                  native_fixture.ROOT / 'tests/fixtures/windows_packaged_update_native.py')
    calls = []
    def status(argv, **options):
        calls.append((argv, options))
        if delayed and len(calls) == 1:
            raise RuntimeError('HTTPS is still starting: ' + 'x' * 5000)
        return json.dumps(private_health)
    monkeypatch.setattr(native_fixture, 'call', status)
    assert subject.candidate_health(tmp_path, tmp_path, native_fixture) == private_health
    assert calls[0] == ([tmp_path / 'bin/amplifier-unified.exe', 'service', 'status', '--json'], {'cwd': tmp_path})
    assert len(calls) == (2 if delayed else 1)
    if delayed:
        assert calls[1] == ([tmp_path / 'bin/amplifier-unified.exe', 'service', 'status', '--wait', '60', '--json'],
                            {'cwd': tmp_path})
    observations = json.loads((tmp_path / 'candidate-health-observations.json').read_text())
    assert observations[-1]['result'] == private_health
    assert [row['kind'] for row in observations] == (['immediate', 'bounded-wait'] if delayed else ['immediate'])
    if delayed:
        assert observations[0]['error'].startswith('HTTPS is still starting: ')
        assert len(observations[0]['error']) == 4000 and 'result' not in observations[0]


@pytest.mark.parametrize('storage_fails', [False, True])
def test_staged_candidate_health_keeps_a_failed_bounded_wait(native_fixture, monkeypatch, tmp_path, storage_fails):
    subject = native_fixture.load('staged_candidate_failed_health_fixture',
                                  native_fixture.ROOT / 'tests/fixtures/windows_packaged_update_native.py')
    failure = RuntimeError('installed owner did not become ready')
    calls = []
    def failed(argv, **options):
        calls.append(argv)
        raise failure
    monkeypatch.setattr(native_fixture, 'call', failed)
    if storage_fails:
        def unavailable(*args):
            raise OSError('observation storage unavailable')
        monkeypatch.setattr(native_fixture, 'save', unavailable)
    with pytest.raises(RuntimeError) as raised:
        subject.candidate_health(tmp_path, tmp_path, native_fixture)
    assert raised.value is failure and len(calls) == 2
    if not storage_fails:
        observations = json.loads((tmp_path / 'candidate-health-observations.json').read_text())
        assert [row['error'] for row in observations] == [str(failure), str(failure)]


@pytest.mark.parametrize('key', ['ok', 'processVerified', 'responding'])
def test_staged_candidate_health_does_not_accept_an_unverified_result(
        native_fixture, private_health, monkeypatch, tmp_path, key):
    subject = native_fixture.load('staged_candidate_unverified_health_fixture',
                                  native_fixture.ROOT / 'tests/fixtures/windows_packaged_update_native.py')
    monkeypatch.setattr(native_fixture, 'call', lambda *args, **kwargs: json.dumps(private_health | {key: False}))
    with pytest.raises(AssertionError):
        subject.candidate_health(tmp_path, tmp_path, native_fixture)
    observations = json.loads((tmp_path / 'candidate-health-observations.json').read_text())
    assert len(observations) == 1 and observations[0]['result'][key] is False


def test_native_repair_runs_the_selected_setup_cleanup_program(native_fixture):
    import re
    source = (native_fixture.ROOT / 'scripts/windows_bootstrap_native.cs').read_text(encoding='utf-8')
    expected = re.search(r'internal const string MaintenanceCleanupCode=@"(.*?)";', source, re.S).group(1)
    assert native_fixture.maintenance_cleanup_source() == expected.replace('""', '"')


def test_native_repair_preservation_detects_changed_and_missing_work(native_fixture, tmp_path):
    subject = native_fixture.load('packaged_repair_snapshot_fixture',
                                  native_fixture.ROOT / 'tests/fixtures/windows_packaged_update_native.py')
    history = tmp_path / 'app/sessions/owned/transcript.jsonl'
    history.parent.mkdir(parents=True)
    history.write_bytes(b'saved work\n')
    baseline = subject.preserved_repair_files(tmp_path)
    assert baseline == {'app/sessions/owned/transcript.jsonl': hashlib.sha256(b'saved work\n').hexdigest()}
    (tmp_path / 'program.exe').write_bytes(b'replacement program')
    assert subject.preserved_repair_files(tmp_path) == baseline
    history.write_bytes(b'changed work\n')
    assert subject.preserved_repair_files(tmp_path) != baseline
    history.unlink()
    assert subject.preserved_repair_files(tmp_path) == {}


def payload(folder, version, revision, target="windows-x86_64"):
    site = folder / "python/Lib/site-packages"
    info = site / f"amplifier_unified-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.4\nName: amplifier-unified\nVersion: {version}\n")
    (info / "direct_url.json").write_text(json.dumps({"url": "file:///build/app.whl",
        "archive_info": {"hashes": {"sha256": "c" * 64}}}))
    (site / "amplifier_web").mkdir()
    stamp = {"schema": 1, "repository": updates.artifacts.REPOSITORY, "version": version, "revision": revision}
    (site / "amplifier_web/release-source.json").write_text(json.dumps(stamp))
    for name in ("python.exe", "pythonw.exe"):
        (folder / "python" / name).write_bytes(b"MZ fixture never executed " + version.encode())
    source = "runtime/sources/" + "d" * 24
    (folder / source).mkdir(parents=True)
    (folder / source / "bundle.md").write_text("fixture")
    (folder / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": [{
        "uri": "git+https://github.com/example/work@main", "revision": "e" * 40, "root": source, "packages": []}]}))
    files = []
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            path.chmod(0o644)
            files.append({"path": path.relative_to(folder).as_posix(), "size": path.stat().st_size,
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mode": 0o644})
    manifest = {"schema_version": 1, "product": "amplifier-unified", "version": version, "source": revision,
        "target": target, "python": "python/python.exe", "files": files, "features": [],
        "runtime": {"schema_version": 1, "sources": "runtime/sources.json", "profiles": ["work"],
                    "local_roots": ["python/Lib/site-packages"]},
        "build_inputs": {"wheels": [{"name": "amplifier-unified", "version": version, "sha256": "c" * 64}]}}
    raw = json.dumps(manifest).encode()
    (folder / "bundle.json").write_bytes(raw)
    delivery = {"url": f"{updates.artifacts.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-{target}.zip",
                "sha256": "f" * 64, "manifestSha256": hashlib.sha256(raw).hexdigest(), "target": target}
    return delivery


def rows(runtime):
    m = runtime.manifest
    return [{"name": "amplifier-unified", "version": m["version"],
             "direct": {"url": "file:///build/app.whl", "archive_info": {"hashes": {"sha256": "c" * 64}}},
             "stamp": {"schema": 1, "repository": updates.artifacts.REPOSITORY,
                       "version": m["version"], "revision": m["source"]}}]


@pytest.fixture
async def installed(tmp_path, monkeypatch, request):
    architecture = "windows-aarch64" if getattr(request, "param", None) == "arm64" else "windows-x86_64"
    monkeypatch.setattr(native, "target", lambda: architecture)
    root, new = tmp_path / "installation", ("2.0.0", "b" * 40)
    old = new if getattr(request, "param", None) == "same-version" else ("1.0.0", "a" * 40)
    home = root / "app"
    (home / "config/services").mkdir(parents=True)
    delivery = payload(root / "host", *old, target=architecture)
    for file in ("bin/amplifier-unified.exe", "uv/uv.exe", "git/cmd/git.exe"):
        path = root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ fixed native helper")
    receipt = {"schema": 2, "kind": native.KIND, "version": old[0], "revision": old[1], "delivery": delivery,
        "launcherSha256": hashlib.sha256((root / "bin/amplifier-unified.exe").read_bytes()).hexdigest(),
        "uv": str(root / "uv/uv.exe"), "git": str(root / "git/cmd/git.exe")}
    (root / native.RECEIPT).write_text(json.dumps(receipt))
    # Exercise the real receipt/inventory/transaction owners. Only Windows ACL
    # transport and subprocess execution are substituted on this POSIX runner.
    from amplifier_web import windows_files, windows_read_files
    @contextmanager
    def directory(path, **kwargs):
        path = Path(path)
        if kwargs.get("create"):
            path.mkdir(parents=True, exist_ok=True)
        class Owned:
            def read_private(self, name, limit):
                # Preserve the native transport contract in this POSIX fixture;
                # a permissive stub previously hid an invalid 16 MiB request.
                assert type(limit) is int and 0 <= limit <= 1024 * 1024
                raw = (path / name).read_bytes()
                assert len(raw) <= limit
                return raw
            def publish_private(self, name, content, *, replace=False):
                target = path / name
                if target.exists() and not replace:
                    raise FileExistsError(name)
                target.write_bytes(content)
            def remove_private(self, name, expected_sha256):
                target = path / name
                assert hashlib.sha256(target.read_bytes()).hexdigest() == expected_sha256
                target.unlink()
        yield Owned()
    monkeypatch.setattr(windows_files, "address", lambda path: Path(path))
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(windows_read_files, "open_file", lambda path: open(path, "rb"))
    from amplifier_web import consumer_installation
    # Keep the shared baseline validator intact. Its platform dispatch is the
    # only difference on this POSIX runner; replacing baseline_runtime itself
    # concealed a missing target in the native record during real refresh.
    monkeypatch.setattr(consumer_installation, "record", native.record)
    import subprocess
    def probe_graph(command, **options):
        assert command[1:4] == ["-B", "-I", "-c"]
        assert command[4] == updates.components.GRAPH_PROBE
        folder = Path(command[0]).parent.parent
        selected = load_runtime(folder, expected_sha256=hashlib.sha256((folder / "bundle.json").read_bytes()).hexdigest())
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows(selected)))
    monkeypatch.setattr(subprocess, "run", probe_graph)
    calls, fault = [], {}
    async def process(*argv, **options):
        argv = list(map(str, argv))
        calls.append(argv)
        assert argv[0].endswith("python.exe"), "no uv/pip/download or alternate interpreter"
        folder = Path(argv[0]).parent.parent
        selected = load_runtime(folder, expected_sha256=hashlib.sha256((folder / "bundle.json").read_bytes()).hexdigest())
        if "amplifier_web.windows_consumer" in argv:
            if fault.get("audit"):
                raise RuntimeError("audit failed")
            proof = await updates.qualify_runtime(selected, run=process)
            save_proof(proof)
            return "{}"
        code = argv[argv.index("-c") + 1]
        if code == updates.components.GRAPH_PROBE:
            return json.dumps(rows(selected))
        if "can_read_candidate" in code or 'print("compatible")' in code:
            return "compatible"
        from amplifier_web.app_updates import PROBE
        assert code == PROBE
        if fault.get("probe") and selected.manifest["version"] == new[0]:
            raise RuntimeError("probe failed")
        report = {key: True for key in ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")}
        return "AMPLIFIER_UPDATE_PROBE=" + json.dumps({**report, "stage": "complete", "version": selected.manifest["version"]})
    def save_proof(checked):
        selected = json.loads((root / native.RECEIPT).read_text())
        proof = {"schema": 2, "receiptDigest": native._digest(selected),
                 "installation": generations.bootstrap_identity(root / "host/python"),
                 "qualification": {**checked, "consumerBundle": selected["delivery"],
                     "version": selected["version"], "revision": selected["revision"]}}
        (root / native.QUALIFICATION).write_text(json.dumps(proof))
    save_proof(await updates.qualify_runtime(native.runtime(root), run=process))
    folder = generations.directory(home, new[1], "1" * 32)
    candidate_delivery = payload(folder / "payload", *new, target=architecture)
    candidate = {"version": new[0], "revision": new[1], "generation": "1" * 32, "consumerBundle": candidate_delivery}
    candidate.update(await updates.qualify_runtime(updates.selected_runtime(folder, candidate), run=process))
    (folder / "validated.json").write_text(json.dumps(candidate))
    (folder / "components.txt").write_text(updates.components.requirements(candidate["componentGraph"]))
    generations.promote(home, candidate, root / "host/python")
    monkeypatch.setattr(sys, "prefix", str(folder / "payload/python"))
    monkeypatch.setattr(refresh, "_WINDOWS", False)
    monkeypatch.setattr(refresh, "_python", lambda prefix, windowless=False: Path(prefix) / ("pythonw.exe" if windowless else "python.exe"))
    class Service:
        launcher = root / "host/python"
        registration = "2" * 32
        up = True
        events = []
        tool_path, launch_roots, github_access = "unused", {}, "anonymous"
        def inside_host(self): return False
        def handoff_in_flight(self): return False
        def running(self): return self.up
        def stop(self): self.events.append("stop"); self.up = False
        def start(self): self.events.append("start"); self.up = True
        async def ready(self, wait):
            return self.up and not (fault.get("health") and native.read(root)["version"] == new[0])
    calls.clear()
    return SimpleNamespace(root=root, home=home, receipt=receipt, calls=calls, process=process,
                           service=Service(), fault=fault, old=old, new=new)


@pytest.fixture
def final_audit(installed, monkeypatch):
    """Observe the real qualification owner behind the substituted subprocess (used by Setup maintenance tests)."""
    t = installed
    process, inventory = t.process, updates.load_runtime
    audits, inventories = [], []
    async def observed(*argv, **options):
        result = await process(*argv, **options)
        if "amplifier_web.windows_consumer" in argv:
            audits.append((list(map(str, argv)), options))
            if t.fault.get("proof-graph") or t.fault.get("proof-binding"):
                path = t.root / native.QUALIFICATION
                proof = json.loads(path.read_text())
                if t.fault.get("proof-graph"):
                    checked = proof["qualification"]
                    checked["componentGraph"].append({"name": "unexpected-package", "version": "1.0.0"})
                    checked["componentDigest"] = updates.components.digest(
                        updates.components.validate_graph(checked["componentGraph"]))
                else:
                    proof["receiptDigest"] = "0" * 64
                path.write_text(json.dumps(proof))
                if t.fault.get("proof-graph"):
                    # This is a valid, bound proof. Only comparison with the
                    # selected app can reject its different component graph.
                    assert native.qualification(t.root) == proof
        return result
    def counted(folder, **options):
        inventories.append((Path(folder), options["expected_sha256"]))
        return inventory(folder, **options)
    t.process = observed
    monkeypatch.setattr(updates, "load_runtime", counted)
    def check():
        from amplifier_web.app_updates import PROBE
        runtime = native.runtime(t.root)
        assert len(audits) == 1
        command, options = audits[0]
        assert command == [str(runtime.python), "-B", "-I", "-m", "amplifier_web.windows_consumer",
                           "--root", str(t.root), "--audit"]
        assert all(options["env"][key] == value for key, value in runtime.environment().items())
        for code in (PROBE, updates.components.GRAPH_PROBE):
            assert sum(call[:5] == [str(runtime.python), "-B", "-I", "-c", code]
                       for call in t.calls) == 1
        assert inventories.count((t.root / "host", runtime.sha256)) == 1
    return check


@pytest.fixture
def prestop_audit(installed, monkeypatch):
    """Observe the real pre-stop qualification owner and post-swap proof binding."""
    t = installed
    inventory = updates.load_runtime
    qualify = updates.qualify_runtime
    build_proof = native.build_qualification_proof
    inventories, qualifications = [], []

    async def observed_qualify(runtime, *, run=None):
        qualifications.append((Path(runtime.folder), t.service.up, list(t.service.events)))
        if t.fault.get("audit"):
            raise RuntimeError("audit failed")
        checked = await qualify(runtime, run=run)
        if t.fault.get("proof-graph"):
            checked = {**checked, "componentGraph": [*checked["componentGraph"], {"name": "unexpected-package", "version": "1.0.0"}]}
            checked["componentDigest"] = updates.components.digest(
                updates.components.validate_graph(checked["componentGraph"]))
        return checked

    def observed_build_proof(root, value, checked, *, installation=None):
        proof = build_proof(root, value, checked, installation=installation)
        if t.fault.get("proof-binding"):
            proof = {**proof, "receiptDigest": "0" * 64}
        return proof

    def counted(folder, **options):
        inventories.append((Path(folder), options["expected_sha256"]))
        return inventory(folder, **options)

    monkeypatch.setattr(updates, "qualify_runtime", observed_qualify)
    monkeypatch.setattr(native, "build_qualification_proof", observed_build_proof)
    monkeypatch.setattr(updates, "load_runtime", counted)

    def check():
        from amplifier_web.app_updates import PROBE
        runtime = native.runtime(t.root)
        assert len(qualifications) == 1
        staged_folder, was_up, events_at_qualify = qualifications[0]
        assert staged_folder == t.root / "launcher-not-used"
        assert was_up is True and events_at_qualify == []
        staged_python = staged_folder / "python/python.exe"
        for code in (PROBE, updates.components.GRAPH_PROBE):
            assert sum(call[:5] == [str(staged_python), "-B", "-I", "-c", code]
                       for call in t.calls) == 1
        assert inventories.count((staged_folder, runtime.sha256)) == 1
        assert native.qualification(t.root)["qualification"]["version"] == t.new[0]
    return check


async def test_native_setup_selection_is_private_and_bound_to_inventory(installed):
    t = installed
    assert native.record(t.home)["bootstrap"] == str(t.root / "host/python")
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    (t.root / "host/python/python.exe").write_bytes(b"MZ tampered")
    with pytest.raises(ValueError, match="inventory"):
        native.runtime(t.root)


@pytest.mark.parametrize("native_window", [True, False], ids=["native window", "browser fallback"])
async def test_running_shortcut_defers_full_payload_inventory_until_a_command_needs_it(
        installed, monkeypatch, native_window):
    from contextlib import nullcontext
    from amplifier_web import (browser_entry, consumer_runtime, deployment, installation_health,
                               windows_consumer as consumer, windows_consumer_desktop as desktop,
                               windows_installation, windows_uninstall)
    t = installed
    spec = SimpleNamespace(python=str(t.root / "host/python/pythonw.exe"),
                           workspace=str(t.root / "workspace"))
    monkeypatch.setattr(service, "_read", lambda home: (
        {"exists": True, "state": 4, "instances": 1, "xml": "exact owned task"}, spec))
    monkeypatch.setattr(consumer, "_one_at_a_time", lambda root: nullcontext())
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda root: False)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["owned"], "pin"))
    events = []
    async def health(home, wait):
        assert home == t.home and wait == 60
        events.append("health")
        return {"ok": True, "processVerified": True, "responding": True}
    monkeypatch.setattr(installation_health, "status", health)
    monkeypatch.setattr(windows_installation, "review_browser_trust",
                        lambda *a, fresh: events.append("trust") or True)
    monkeypatch.setattr(desktop, "launch", lambda root: events.append("native") or native_window)
    # Keep the real environment and complete runtime verifier. Only its native
    # private transport and final browser command are fixture boundaries.
    monkeypatch.setattr(consumer.os, "environ", dict(consumer.os.environ))
    from amplifier_web import host_dependencies
    monkeypatch.setattr(host_dependencies, "private_shell", lambda home: None)
    validate = consumer_runtime.validate_bundle
    def inventory(folder, **options):
        events.append("inventory")
        return validate(folder, **options)
    monkeypatch.setattr(consumer_runtime, "validate_bundle", inventory)
    async def opened(command, environment):
        events.append("browser")
        assert environment["AMPLIFIER_CONSUMER_BUNDLE"] == str(t.root / "host")
        assert environment["AMPLIFIER_CONSUMER_BUNDLE_SHA256"] == t.receipt["delivery"]["manifestSha256"]
        return True
    monkeypatch.setattr(consumer, "browser_opened", opened)
    for _ in range(2):
        result = await consumer._start(t.root, t.receipt, True, None)
        assert result["health"]["ok"]
    expected = ["health", "trust", "native"]
    if not native_window:
        expected += ["inventory", "browser"]
    assert events == expected * 2
    assert t.calls == []  # No subprocess status, start, stop or update.


@pytest.mark.parametrize('installed', ['same-version'], indirect=True)
async def test_same_version_active_payload_settles_without_duplicate_or_metadata_change(installed):
    t = installed
    before = generations.bootstrap_identity(t.root / 'host/python')
    target = generations.active(t.home)
    assert target['version'] == t.old[0] == t.new[0]
    assert refresh.plan(t.service, t.home)['action'] == 'refresh'
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result['ok'] and result['ready']
    assert generations.active(t.home) is None
    assert generations.bootstrap_identity(t.root / 'host/python') == before
    assert native.runtime(t.root).manifest['source'] == t.new[1]


async def test_shared_baseline_reads_complete_native_installation_binding(installed):
    from amplifier_web import consumer_installation
    t = installed
    record = native.record(t.home)
    selected = consumer_installation.baseline_runtime(t.home)
    assert record['target'] == record['delivery']['target'] == 'windows-x86_64'
    assert selected.python == t.root / 'host/python/python.exe'
    assert selected.manifest['source'] == t.old[1]
    assert selected.sha256 == record['delivery']['manifestSha256']


@pytest.mark.parametrize("mutation", ["launcher", "platform", "manifest", "qualification"])
async def test_changed_setup_receipt_never_becomes_an_update_target(installed, mutation):
    t = installed
    if mutation == "launcher":
        (t.root / "bin/amplifier-unified.exe").write_bytes(b"MZ changed")
    elif mutation == "qualification":
        proof = json.loads((t.root / native.QUALIFICATION).read_text())
        proof["receiptDigest"] = "0" * 64
        (t.root / native.QUALIFICATION).write_text(json.dumps(proof))
    else:
        receipt = dict(t.receipt)
        receipt["delivery"]["target" if mutation == "platform" else "manifestSha256"] = "linux-x86_64" if mutation == "platform" else "0" * 64
        (t.root / native.RECEIPT).write_text(json.dumps(receipt))
    with pytest.raises(ValueError):
        native.record(t.home)
    assert not t.service.events


@pytest.mark.parametrize("installed", [None, "arm64"], indirect=True)
async def test_complete_refresh_runs_from_one_selected_installed_payload(installed, prestop_audit):
    t = installed
    original = (t.root / "host/bundle.json").read_bytes()
    target = generations.active(t.home)
    expected = (target["folder"] / "payload/bundle.json").read_bytes()
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] and result["ready"] and t.service.events == ["stop", "start"], result
    assert (t.root / "host/bundle.json").read_bytes() == expected
    assert (Path(result["previousLauncher"]) / "bundle.json").read_bytes() == original
    assert native.record(t.home)["revision"] == t.new[1]
    assert generations.active(t.home) is None
    task = SimpleNamespace(python=str(t.root / "host/python/pythonw.exe"), data_dir=str(t.home))
    python, current = service._launch_python(task)
    assert Path(python) == t.root / "host/python/pythonw.exe" and current is None
    # The helper still executes from the staged payload. Retention must leave
    # it until this process exits, while the restarted host uses the stable one.
    assert target["folder"].is_dir()
    assert not any('print("compatible")' in part for call in t.calls for part in call)
    assert not refresh.unfinished(t.home)
    prestop_audit()


async def test_complete_refresh_removes_pointer_before_starting_successor(installed):
    t = installed
    start = t.service.start
    observations = []
    def starting():
        observations.append((generations.active(t.home), native.record(t.home)["revision"]))
        start()
    t.service.start = starting
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] and observations == [(None, t.new[1])]


async def test_landed_pointer_settlement_failure_restores_original_selection(installed, monkeypatch):
    t = installed
    pointer = t.home / "updates/application-active.json"
    saved = pointer.read_bytes()
    settle = generations.settle_at_bootstrap
    def fail_after_settle(*args):
        settle(*args)
        assert not pointer.exists()
        raise OSError("lost result after the pointer was retired")
    monkeypatch.setattr(generations, "settle_at_bootstrap", fail_after_settle)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert not result["ok"] and result["rolledBack"] and result["ready"]
    assert pointer.read_bytes() == saved
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    assert not refresh.unfinished(t.home)


@pytest.mark.parametrize("installed", [None, "arm64"], indirect=True)
@pytest.mark.parametrize("failure", ["probe", "audit", "health", "proof-graph", "proof-binding"])
async def test_failed_complete_refresh_restores_payload_receipt_and_pointer(installed, prestop_audit, failure):
    t = installed
    saved = {p: p.read_bytes() for p in (t.root / "host/bundle.json", t.root / native.RECEIPT,
             t.root / native.QUALIFICATION, t.home / "updates/application-active.json")}
    t.fault[failure] = True
    result = await refresh.refresh(t.service, t.home, process=t.process)
    if failure in {"probe", "audit", "proof-graph"}:
        # Pre-stop qualification failures never stop Amplifier or modify live files.
        assert result["ok"] is False and result["rolledBack"] is False and result["state"] == "unchanged"
        assert result["ready"] and t.service.events == []
    else:
        assert result["ok"] is False and result["rolledBack"] and result["ready"]
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    assert not refresh.unfinished(t.home)


async def test_task_uses_exact_packaged_windowless_generation(installed, monkeypatch):
    t = installed
    task = SimpleNamespace(python=str(t.root / "host/python/pythonw.exe"), data_dir=str(t.home))
    inventories = []
    original = updates.load_runtime
    def counted(*args, **kwargs):
        inventories.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(updates, "load_runtime", counted)
    python, target, verified = service._launch_selection(task)
    native.apply_environment(t.home, verified)
    import os
    assert all(os.environ[key] == value for key, value in verified.environment().items())
    assert Path(python) == target["folder"] / "payload/python/pythonw.exe"
    assert native.bootstrap(task.python, t.home) == t.root / "host/python"
    assert inventories == [target["folder"] / "payload"]
    assert service._launch_python(task) == (python, target)
    assert inventories == [target["folder"] / "payload"] * 2, "a later launch verifies independently"


async def test_task_environment_still_verifies_the_stable_payload(installed, monkeypatch):
    t = installed
    monkeypatch.setattr(sys, "prefix", str(t.root / "host/python"))
    inventories = []
    original = native.runtime
    def counted(root):
        inventories.append(root)
        return original(root)
    monkeypatch.setattr(native, "runtime", counted)
    native.apply_environment(t.home, None)
    assert inventories == [t.root]


@pytest.mark.parametrize('baseline', [False, True])
@pytest.mark.parametrize('changed', ['qualification', 'manifest', 'preparation'])
async def test_host_prepares_serving_observation_before_listener_without_another_scan(
        installed, monkeypatch, baseline, changed):
    import io
    import os
    from amplifier_web import cli, consumer_runtime, host_dependencies, windows_hidden_console, windows_task_runtime
    t = installed
    active = generations.active(t.home)
    folder = t.root / 'host' if baseline else active['folder'] / 'payload'
    marker = t.root / native.QUALIFICATION if baseline else active['folder'] / 'validated.json'
    if baseline:
        # The original stable installation (also selected after rollback).
        (t.home / 'updates/application-active.json').unlink()
        monkeypatch.setattr(sys, 'prefix', str(folder / 'python'))
    spec = SimpleNamespace(python=str(t.root / 'host/python/pythonw.exe'),
                           data_dir=str(t.home), workspace=str(t.home), supervised=True)
    events, reads = [], []
    class Runner:
        exit_code = 0
        def __init__(self, spec): events.append('starting')
        def phase(self, phase): events.append(phase)
        def stop_requested(self): return False
    monkeypatch.setattr(windows_hidden_console, 'ensure_hidden_console', lambda: {'status': 'hidden'})
    monkeypatch.setattr(service, '_read', lambda home: ({'state': 4}, spec))
    monkeypatch.setattr(windows_task_runtime, 'Runner', Runner)
    monkeypatch.setattr(windows_task_runtime, 'PrivateLog', lambda spec: io.StringIO())
    monkeypatch.setattr(service, 'sys', SimpleNamespace(executable=str(folder / 'python/pythonw.exe'), argv=[]))
    def prepare():
        if changed == 'preparation':
            (folder / 'python/pythonw.exe').write_bytes(b'MZ changed during preparation')
    monkeypatch.setattr(host_dependencies, 'prepare_environment', prepare)
    monkeypatch.setattr(cli, '_parse', lambda: None)
    # Exercise the real Windows receipt signatures without changing this
    # POSIX test process's Path or operating-system implementation.
    monkeypatch.setattr(updates, 'os', SimpleNamespace(name='nt', environ=os.environ))
    updates._observed_runtime.cache_clear()
    original = consumer_runtime.load_runtime
    original_fast = consumer_runtime._load_runtime_for_worker
    fast_reads = []
    def inventory(*args, **kwargs):
        reads.append((Path(args[0]), 'listening' in events))
        return original(*args, **kwargs)
    def fast_inventory(*args, **kwargs):
        fast_reads.append((Path(args[0]), 'listening' in events))
        return original_fast(*args, **kwargs)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', inventory)
    monkeypatch.setattr(consumer_runtime, '_load_runtime_for_worker', fast_inventory)
    monkeypatch.setattr(updates, 'load_runtime', inventory)
    expected_before_listen = [(folder, False)] if baseline else [(folder, False), (folder, False)]
    def serve(*args, **kwargs):
        # Baseline startup runs one manifest-only read in apply_environment and
        # one authoritative full scan in running_runtime after prepare_environment;
        # active-generation startup retains launch verification plus fresh
        # post-GRAPH_PROBE/post-preparation observation. Neither runs another
        # scan once listening.
        assert reads == expected_before_listen
        assert fast_reads == ([(folder, False)] if baseline else [])
        events.append('listening')
        first = updates.running_runtime(t.home)
        assert first is updates.running_runtime(t.home)
        assert len(reads) == len(expected_before_listen)
        if changed == 'qualification':
            (folder / 'python/pythonw.exe').write_bytes(b'MZ changed after preparation')
            marker.write_bytes(marker.read_bytes() + b'\n')
        else:
            manifest = folder / 'bundle.json'
            manifest.write_bytes(manifest.read_bytes() + b'\n')
        with pytest.raises(ValueError, match='inventory' if changed == 'qualification'
                           else 'Bundle differs from the selected release'):
            updates.running_runtime(t.home)
        assert reads == [*expected_before_listen, (folder, True)]
    monkeypatch.setattr(cli, '_serve', serve)
    try:
        if changed == 'preparation':
            # Neither cli nor host.config/deployment/session_files/yaml/filelock may
            # be imported before full post-preparation verification passes.
            blocked_modules = (
                'amplifier_web.cli',
                'amplifier_web.host.config',
                'amplifier_web.deployment',
                'amplifier_web.session_files',
                'yaml',
                'filelock',
            )
            saved_mods = {name: sys.modules.pop(name, None) for name in blocked_modules}
            import builtins
            real_import = builtins.__import__
            unexpected_imports = []
            def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
                pkg = (globals or {}).get('__package__') or ''
                blocked_hit = name in blocked_modules
                if not blocked_hit and level == 1 and pkg == 'amplifier_web':
                    if name == 'host.config' or (fromlist and any(f'amplifier_web.{item}' in blocked_modules for item in fromlist)):
                        blocked_hit = True
                if blocked_hit:
                    unexpected_imports.append((name, fromlist))
                    raise AssertionError(f'{name} must not be imported before running_runtime verifies the payload')
                return real_import(name, globals, locals, fromlist, level)
            monkeypatch.setattr(builtins, '__import__', guarded_import)
            try:
                with pytest.raises(ValueError, match='inventory'):
                    service._serve_host(spec)
            finally:
                for name, mod in saved_mods.items():
                    if mod is not None:
                        sys.modules[name] = mod
            assert not unexpected_imports
            assert events == ['starting', 'failed']
            assert reads == expected_before_listen
            assert fast_reads == ([(folder, False)] if baseline else [])
        else:
            assert service._serve_host(spec) == 0
            assert events == ['starting', 'listening', 'stopped']
    finally:
        updates._observed_runtime.cache_clear()


def test_new_payload_names_remain_foreign_to_legacy_uninstall():
    from amplifier_web import windows_uninstall as uninstall
    names = ["host", "bin", "host.zip"]
    assert uninstall.sort(names)["foreign"] == names
    selected = uninstall.sort(names, packaged=True)
    assert selected["running"] == ["host", "bin"] and selected["program"] == ["host.zip"]
    assert uninstall.altered(["Host"], packaged=True) == ["Host"]
    assert uninstall.altered(["Host"]) == []


async def test_native_companion_observes_actual_generation_without_restarting(installed, monkeypatch):
    from amplifier_web import deployment, tls, installation_health
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)
    seen = []
    async def status(home, wait):
        seen.append((home, wait))
        return {'ok': True, 'processVerified': True, 'responding': True}
    monkeypatch.setattr(installation_health, 'status', status)
    observed = await native.observe_installed(t.root)
    assert observed['ok'] and observed['service']['ready']
    assert (observed['version'], observed['revision']) == t.new
    assert observed['network'] == {'origin': 'https://localhost:23456', 'caFingerprint': 'f' * 64,
                                   'caCertificate': str(t.home / 'config/tls/ca.crt')}
    assert observed['browserTrustVerified'] is False
    assert seen == [(t.home, 0)] and t.service.events == []


async def test_native_companion_observation_rejects_another_task(installed, monkeypatch):
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'other/Scripts/pythonw.exe'))))
    with pytest.raises(ValueError, match='another installation'):
        await native.observe_installed(t.root)
    assert t.service.events == []


async def test_complete_failed_payload_is_recorded_for_retention_without_early_deletion(installed, monkeypatch):
    t = installed
    t.fault['probe'] = True
    async def forbidden(_):
        pytest.fail('The complete failed copy must remain owned until retention proves it inactive')
    monkeypatch.setattr(refresh, '_discard', forbidden)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result['ok'] is False and result['state'] == 'unchanged' and result['ready']
    assert t.service.events == []
    kept = refresh.read_json(t.home, refresh.KEPT)
    unused = Path(kept['paths'][0])
    proof = kept['proofs'][str(unused)]
    assert unused.name == 'launcher-not-used' and unused.is_dir()
    assert proof['kind'] == 'unused-launcher'
    assert native.repair_snapshot(unused, expected_sha256=proof['manifestSha256']) == proof['snapshot']
    assert refresh.unfinished(t.home) is None


def test_candidate_first_chat_passes_owned_qualified_home(native_fixture, monkeypatch, tmp_path):
    subject = native_fixture.load('candidate_first_chat_fixture',
                                  native_fixture.ROOT / 'tests/fixtures/windows_packaged_update_native.py')
    digest, source = 'a' * 64, 'b' * 40
    monkeypatch.setattr(native, 'read', lambda root: {'delivery': {'manifestSha256': digest}, 'revision': source})
    calls = []
    evidence = tmp_path / 'evidence'
    evidence.mkdir()

    def record(argv, **options):
        calls.append((argv, options))
        out = Path(argv[argv.index('--output') + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / 'first-chat-result.json').write_text(json.dumps({
            'ok': True, 'workersExited': True, 'payloadUnchanged': True,
            'completedGenerations': 1, 'source': source, 'events': [], 'workerStderr': {},
        }))
        return ''

    monkeypatch.setattr(native_fixture, 'call', record)
    result = subject.candidate_first_chat(tmp_path, evidence, 'AmplifierPackaged-test', native_fixture)
    assert result['ok'] is True and len(calls) == 1
    argv, options = calls[0]
    assert options == {'cwd': tmp_path, 'timeout': 420}
    assert argv[argv.index('--qualified-home') + 1] == tmp_path / 'app'
    assert argv[argv.index('--output') + 1] == tmp_path / 'updated-first-chat-proof'


def test_windows_packaged_host_fixture_passes_qualified_home_to_first_chat(native_fixture):
    import ast
    source = (native_fixture.ROOT / 'tests/fixtures/windows_packaged_host_native.py').read_text()
    tree = ast.parse(source)
    invocations = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.List)
        and any(isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                and 'consumer_first_chat.py' in elt.value for elt in ast.walk(node))
    ]
    assert len(invocations) == 1
    strings = [elt.value for elt in invocations[0].elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
    assert '--qualified-home' in strings
    qualified_arg = invocations[0].elts[invocations[0].elts.index(
        next(e for e in invocations[0].elts if isinstance(e, ast.Constant) and e.value == '--qualified-home')
    ) + 1]
    assert isinstance(qualified_arg, ast.Name) and qualified_arg.id == 'home'


async def test_observe_installed_skips_full_payload_hash_and_graph_probe(installed, monkeypatch):
    import subprocess
    from amplifier_web import (
        application_generations as generations,
        consumer_bundles,
        consumer_runtime,
        consumer_updates,
        deployment,
        installation_health,
        tls,
    )
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)

    def forbidden(*args, **kwargs):
        pytest.fail('observe_installed must not run full payload hashing or GRAPH_PROBE')

    monkeypatch.setattr(generations, 'verify_candidate', forbidden)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_updates, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_bundles, '_verify_members', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)

    async def status(home, wait):
        assert wait == 0
        return {'ok': True, 'processVerified': True, 'responding': True}

    monkeypatch.setattr(installation_health, 'status', status)
    observed = await native.observe_installed(t.root)
    assert observed['ok'] and observed['service']['ready']
    assert (observed['version'], observed['revision']) == t.new


def test_payload_main_observe_skips_baseline_and_active_full_hash(installed, monkeypatch, capsys):
    import subprocess
    from amplifier_web import (
        application_generations as generations,
        consumer_bundles,
        consumer_runtime,
        consumer_updates,
        deployment,
        installation_health,
        tls,
        windows_consumer,
    )
    t = installed
    for name in ('shared', 'ownership', 'capture', 'import', 'tools', 'tool-bin',
                 'cache', 'python', 'python-bin', 'temp'):
        (t.root / name).mkdir(exist_ok=True)
    monkeypatch.setattr(windows_consumer, 'source_store', lambda root: root / 'store')
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)

    def forbidden(*args, **kwargs):
        pytest.fail('main(--consumer-setup-observe) must not run full payload hashing or GRAPH_PROBE')

    monkeypatch.setattr(generations, 'verify_candidate', forbidden)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_updates, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_bundles, '_verify_members', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)

    async def status(home, wait):
        assert wait == 0
        return {'ok': True, 'processVerified': True, 'responding': True}

    monkeypatch.setattr(installation_health, 'status', status)
    native.main(['--root', str(t.root), '--', '--consumer-setup-observe'])
    observed = json.loads(capsys.readouterr().out)
    assert observed['ok'] and observed['service']['ready']
    assert (observed['version'], observed['revision']) == t.new


async def test_start_installed_retains_full_active_verification(installed, monkeypatch):
    from amplifier_web import (
        application_generations as generations,
        deployment,
        installation_health,
        tls,
        windows_consumer,
    )
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)

    async def already_running(root, *, open_browser=False):
        assert open_browser is False
        return {'background': True}

    async def status(home, wait):
        return {'ok': True, 'processVerified': True, 'responding': True}

    verified = []
    monkeypatch.setattr(windows_consumer, 'launch', already_running)
    monkeypatch.setattr(installation_health, 'status', status)
    monkeypatch.setattr(generations, 'verify_candidate', lambda target: verified.append(target))

    observed = await native.start_installed(t.root)
    assert observed['ok'] and observed['service']['ready']
    assert len(verified) == 1

    # Failed full verification must not be reported as a successful start_installed.
    monkeypatch.setattr(generations, 'verify_candidate', lambda target: (_ for _ in ()).throw(
        ValueError('Active consumer packages differ from their qualification')))
    with pytest.raises(ValueError, match='differ from their qualification'):
        await native.start_installed(t.root)


@pytest.mark.parametrize('tamper', ['manifest', 'sources', 'pythonw', 'version'])
async def test_observe_installed_rejects_broken_active_generation_without_full_walk(installed, monkeypatch, tamper):
    from amplifier_web import application_generations as generations, deployment, tls, installation_health
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)

    async def status(home, wait):
        return {'ok': True, 'processVerified': True, 'responding': True}

    monkeypatch.setattr(installation_health, 'status', status)
    active = generations.active(t.home)
    assert active is not None
    payload_dir = Path(active['folder']) / 'payload'
    if tamper == 'manifest':
        (payload_dir / 'bundle.json').write_text('{"tampered": true}')
    elif tamper == 'sources':
        (payload_dir / 'runtime/sources.json').write_text('{"tampered": true}')
    elif tamper == 'pythonw':
        (payload_dir / 'python/pythonw.exe').unlink()
    elif tamper == 'version':
        validated_path = Path(active['folder']) / 'validated.json'
        data = json.loads(validated_path.read_text())
        data['version'] = '9.9.9'
        validated_path.write_text(json.dumps(data))
    with pytest.raises((ValueError, FileNotFoundError)):
        await native.observe_installed(t.root)


async def test_observe_installed_marks_not_ready_when_stopped_or_generation_changes(installed, monkeypatch):
    from amplifier_web import application_generations as generations, deployment, tls, installation_health
    t = installed
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    monkeypatch.setattr(service, '_read', lambda home: ({'exists': True}, SimpleNamespace(
        python=str(t.root / 'host/python/pythonw.exe'))))
    config = deployment.validate_server({
        'port': 23456, 'public_origins': ['https://localhost:23456'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, *, create: config)
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'f' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)

    # Stopped service returns ok=False promptly without starting the service.
    async def stopped_status(home, wait):
        assert wait == 0
        return {'ok': False, 'service': 'stopped', 'responding': False}

    monkeypatch.setattr(installation_health, 'status', stopped_status)
    stopped = await native.observe_installed(t.root)
    assert not stopped['ok'] and not stopped['service']['ready']
    assert t.service.events == []

    # Active generation changing from None -> active during observation prevents stale ready=True.
    current = generations.active(t.home)
    calls = iter([None, current])
    monkeypatch.setattr(generations, 'active', lambda home: next(calls))

    async def healthy_status(home, wait):
        return {'ok': True, 'processVerified': True, 'responding': True}

    monkeypatch.setattr(installation_health, 'status', healthy_status)
    changed = await native.observe_installed(t.root)
    assert not changed['ok'] and not changed['service']['ready']


def test_payload_main_service_status_skips_full_hash_and_delegate_while_enforcing_binding(installed, monkeypatch, capsys):
    import subprocess
    from amplifier_web import (
        application_generations as generations,
        consumer_bundles,
        consumer_runtime,
        consumer_updates,
        host_dependencies,
        installation_health,
        windows_consumer,
    )
    t = installed
    for name in ('shared', 'ownership', 'capture', 'import', 'tools', 'tool-bin',
                 'cache', 'python', 'python-bin', 'temp'):
        (t.root / name).mkdir(exist_ok=True)
    monkeypatch.setattr(windows_consumer, 'source_store', lambda root: root / 'store')
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    prepared = []
    monkeypatch.setattr(host_dependencies, 'prepare_environment', lambda: prepared.append(True))

    def forbidden(*args, **kwargs):
        pytest.fail('service status fast path must not run full hashing, GRAPH_PROBE, or delegate()')

    monkeypatch.setattr(generations, 'delegate', forbidden)
    monkeypatch.setattr(generations, 'verify_candidate', forbidden)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_updates, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_bundles, '_verify_members', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)

    seen_calls = []

    async def fake_status(home, wait=0, *, maintenance=False):
        seen_calls.append((Path(home), wait, maintenance))
        return {'ok': True, 'service': 'running', 'responding': True, 'message': 'Ready.'}

    monkeypatch.setattr(installation_health, 'status', fake_status)

    # Bootstrap (0.145.22-like) older than active generation (t.new): succeeds via fast path, prints JSON.
    native.main(['--root', str(t.root), '--', '--data-dir', str(t.home), 'service', 'status', '--json', '--wait', '5'])
    out = json.loads(capsys.readouterr().out)
    assert out['ok'] is True and out['service'] == 'running'
    assert seen_calls == [(t.home, 5, True)]
    assert prepared == [True]

    # Foreign --data-dir is still rejected.
    with pytest.raises(ValueError, match='another data folder'):
        native.main(['--root', str(t.root), '--', '--data-dir', str(t.root / 'other'), 'service', 'status', '--json'])

    # Non-ok status exits with code 1.
    async def down_status(home, wait=0, *, maintenance=False):
        return {'ok': False, 'service': 'stopped', 'responding': False, 'message': 'Stopped.'}

    monkeypatch.setattr(installation_health, 'status', down_status)
    with pytest.raises(SystemExit) as exited:
        native.main(['--root', str(t.root), '--', 'service', 'status', '--json'])
    assert exited.value.code == 1
    assert json.loads(capsys.readouterr().out)['ok'] is False

    # --workspace, non-ASCII digits, or non-status commands keep full verification and delegate().
    assert native._parse_readonly_service_status(['--workspace', str(t.root), 'service', 'status', '--json']) is None
    assert native._parse_readonly_service_status(['service', 'status', '--unknown']) is None
    assert native._parse_readonly_service_status(['service', 'status', '--wait', '²']) is None
    assert native._parse_readonly_service_status(['service', 'status', '--wait=²']) is None
    assert native._parse_readonly_service_status(['runtime', 'status', '--json']) is None
    assert native._parse_readonly_service_status(['status', '--json']) is None
    assert native._parse_readonly_service_status(['service', 'status', '--data-dir', str(t.home)]) is None

    # Tampered active generation (missing pythonw.exe) raises before calling installation_health.status().
    active = generations.active(t.home)
    assert active is not None
    (Path(active['folder']) / 'payload/python/pythonw.exe').unlink()
    monkeypatch.setattr(installation_health, 'status', forbidden)
    with pytest.raises((ValueError, FileNotFoundError)):
        native.main(['--root', str(t.root), '--', 'service', 'status', '--json'])


def test_payload_main_service_stop_skips_full_hash_and_delegate_while_enforcing_binding(installed, monkeypatch):
    import subprocess
    from amplifier_web import (
        application_generations as generations,
        consumer_bundles,
        consumer_runtime,
        consumer_updates,
        deployment_service,
        host_dependencies,
        windows_consumer,
    )
    t = installed
    for name in ('shared', 'ownership', 'capture', 'import', 'tools', 'tool-bin',
                 'cache', 'python', 'python-bin', 'temp'):
        (t.root / name).mkdir(exist_ok=True)
    monkeypatch.setattr(windows_consumer, 'source_store', lambda root: root / 'store')
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))
    prepared = []
    monkeypatch.setattr(host_dependencies, 'prepare_environment', lambda: prepared.append(True))

    def forbidden(*args, **kwargs):
        pytest.fail('service stop fast path must not run full hashing, GRAPH_PROBE, or delegate()')

    monkeypatch.setattr(generations, 'delegate', forbidden)
    monkeypatch.setattr(generations, 'verify_candidate', forbidden)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_updates, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_bundles, '_verify_members', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)

    stopped = []
    monkeypatch.setattr(deployment_service, 'command', lambda name, data_dir: stopped.append((name, Path(data_dir))))

    # Plain `service stop`, `--data-dir <home> service stop`, and `service stop --json` all use fast path.
    native.main(['--root', str(t.root), '--', 'service', 'stop'])
    native.main(['--root', str(t.root), '--', '--data-dir', str(t.home), 'service', 'stop'])
    native.main(['--root', str(t.root), '--', 'service', 'stop', '--json'])
    assert stopped == [('stop', t.home)] * 3
    assert len(prepared) == 3

    # Foreign --data-dir is still rejected before invoking stop.
    stopped.clear()
    with pytest.raises(ValueError, match='another data folder'):
        native.main(['--root', str(t.root), '--', '--data-dir', str(t.root / 'other'), 'service', 'stop'])
    assert stopped == []

    # Stop failures exit with the same SystemExit message as cli.main.
    def fail_stop(name, data_dir):
        raise RuntimeError('stop refused')

    monkeypatch.setattr(deployment_service, 'command', fail_stop)
    with pytest.raises(SystemExit, match='Service stop did not complete: stop refused'):
        native.main(['--root', str(t.root), '--', 'service', 'stop'])

    # Stopping still works even when an active generation is missing pythonw.exe.
    monkeypatch.setattr(deployment_service, 'command', lambda name, data_dir: stopped.append((name, Path(data_dir))))
    active = generations.active(t.home)
    assert active is not None
    (Path(active['folder']) / 'payload/python/pythonw.exe').unlink()
    native.main(['--root', str(t.root), '--', 'service', 'stop'])
    assert stopped == [('stop', t.home)]

    # Strict parser rejects --replace, --workspace, trailing --data-dir, unknown flags, and non-stop commands.
    assert native._parse_service_stop(['service', 'stop']) is True
    assert native._parse_service_stop(['--data-dir', str(t.home), 'service', 'stop', '--json']) is True
    assert native._parse_service_stop(['--data-dir=' + str(t.home), 'service', 'stop', '--verbose', '--wait', '5']) is True
    assert native._parse_service_stop(['service', 'stop', '--replace']) is False
    assert native._parse_service_stop(['--workspace', str(t.root), 'service', 'stop']) is False
    assert native._parse_service_stop(['service', 'stop', '--data-dir', str(t.home)]) is False
    assert native._parse_service_stop(['service', 'stop', '--unknown']) is False
    assert native._parse_service_stop(['service', 'stop', '--wait', '\u00b2']) is False
    assert native._parse_service_stop(['service', 'stop', 'extra']) is False
    assert native._parse_service_stop(['service', 'start']) is False
    assert native._parse_service_stop(['service', 'restart']) is False
    assert native._parse_service_stop(['service', 'install']) is False
    assert native._parse_service_stop(['service', 'uninstall']) is False
    assert native._parse_service_stop(['serve']) is False


def test_payload_main_metadata_commands_skip_full_hash_and_delegate_strictly(installed, monkeypatch, capsys):
    import subprocess
    from amplifier_web import (
        application_generations as generations,
        consumer_bundles,
        consumer_runtime,
        consumer_updates,
        windows_consumer,
    )
    t = installed
    for name in ('shared', 'ownership', 'capture', 'import', 'tools', 'tool-bin',
                 'cache', 'python', 'python-bin', 'temp'):
        (t.root / name).mkdir(exist_ok=True)
    monkeypatch.setattr(windows_consumer, 'source_store', lambda root: root / 'store')
    monkeypatch.setattr(native, 'installation', lambda root: (t.root, native.read(root)))

    def forbidden(*args, **kwargs):
        pytest.fail('metadata fast path must not run full hashing, GRAPH_PROBE, or delegate()')

    monkeypatch.setattr(generations, 'delegate', forbidden)
    monkeypatch.setattr(generations, 'verify_candidate', forbidden)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_updates, 'load_runtime', forbidden)
    monkeypatch.setattr(consumer_bundles, '_verify_members', forbidden)
    monkeypatch.setattr(subprocess, 'run', forbidden)

    # --version reports the active generation's version without full hashing.
    native.main(['--root', str(t.root), '--', '--version'])
    assert capsys.readouterr().out.strip() == f'amplifier {t.new[0]}'

    # --data-dir <home> --version also succeeds.
    native.main(['--root', str(t.root), '--', '--data-dir', str(t.home), '--version'])
    assert capsys.readouterr().out.strip() == f'amplifier {t.new[0]}'

    # --help, -h, and subcommand help print help and exit 0 without full hashing.
    for argv in (['--help'], ['-h'], ['service', '--help'], ['config', 'get', '-h'],
                 ['--data-dir', str(t.home), '--help']):
        with pytest.raises(SystemExit) as exited:
            native.main(['--root', str(t.root), '--', *argv])
        assert exited.value.code == 0
        out = capsys.readouterr().out
        assert 'usage:' in out

    # Foreign --data-dir is rejected for both --version and --help.
    for argv in (['--data-dir', str(t.root / 'other'), '--version'],
                 ['--data-dir', str(t.root / 'other'), '--help']):
        with pytest.raises(ValueError, match='another data folder'):
            native.main(['--root', str(t.root), '--', *argv])

    # Tampered active generation is rejected for --version.
    active = generations.active(t.home)
    assert active is not None
    (Path(active['folder']) / 'payload/python/pythonw.exe').unlink()
    with pytest.raises((ValueError, FileNotFoundError)):
        native.main(['--root', str(t.root), '--', '--version'])

    # Without an active generation, --version reports the baseline version.
    (t.home / 'updates/application-active.json').unlink()
    native.main(['--root', str(t.root), '--', '--version'])
    assert capsys.readouterr().out.strip() == f'amplifier {t.old[0]}'

    # Strict parser rejects spoofed, combined, or non-metadata invocations.
    assert native._parse_metadata_command(['--version']) == ('version',)
    assert native._parse_metadata_command(['--data-dir=' + str(t.home), '--version']) == ('version',)
    assert native._parse_metadata_command(['--help']) == ('help', ['--help'])
    assert native._parse_metadata_command(['-h']) == ('help', ['-h'])
    assert native._parse_metadata_command(['service', '--help']) == ('help', ['service', '--help'])
    assert native._parse_metadata_command(['config', 'set', '-h']) == ('help', ['config', 'set', '-h'])
    assert native._parse_metadata_command([]) is None
    assert native._parse_metadata_command(['-V']) is None
    assert native._parse_metadata_command(['version']) is None
    assert native._parse_metadata_command(['help']) is None
    assert native._parse_metadata_command(['--version', 'serve']) is None
    assert native._parse_metadata_command(['--workspace', str(t.root), '--version']) is None
    assert native._parse_metadata_command(['run', '--', '--help']) is None
    assert native._parse_metadata_command(['run', '--help', 'prompt']) is None
    assert native._parse_metadata_command(['serve', '--port', '8080']) is None
    assert native._parse_metadata_command(['unknown-subcommand', '--help']) is None
    assert native._parse_metadata_command(['config', 'unknown', '--help']) is None
    assert native._parse_metadata_command(['--data-dir', '--version']) is None
    assert native._parse_metadata_command(['--data-dir']) is None


def test_payload_cli_subcommands_match_cli_parser_and_wait_bounds(monkeypatch):
    import argparse
    from amplifier_web import cli

    captured = {}

    class _Captured(Exception):
        pass

    def capture_parse(self, *args, **kwargs):
        captured['parser'] = self
        raise _Captured()

    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', capture_parse)
    with pytest.raises(_Captured):
        cli._parse()

    parser = captured['parser']
    subparsers_action = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    assert set(subparsers_action.choices) == set(native._CLI_SUBCOMMANDS)
    config_parser = subparsers_action.choices['config']
    config_subparsers = next(action for action in config_parser._actions if isinstance(action, argparse._SubParsersAction))
    assert set(config_subparsers.choices) == set(native._CLI_CONFIG_SUBCOMMANDS)

    # _parse_wait enforces [0, 120] and safely rejects huge digit strings without ValueError.
    assert native._parse_wait('0') == 0
    assert native._parse_wait('120') == 120
    assert native._parse_wait('121') is None
    assert native._parse_wait('-1') is None
    assert native._parse_wait('9' * 10000) is None
    assert native._parse_service_stop(['service', 'stop', '--wait', '9' * 10000]) is False
    assert native._parse_readonly_service_status(['service', 'status', '--wait=' + '9' * 10000]) is None


def test_baseline_running_runtime_cold_imports_avoid_app_dependencies_before_inventory(installed):
    import hashlib
    import subprocess
    from amplifier_web import consumer_installation
    t = installed
    folder = t.root / 'host'
    (t.home / 'updates/application-active.json').unlink()
    manifest_sha = hashlib.sha256((folder / 'bundle.json').read_bytes()).hexdigest()
    inst = consumer_installation.record(t.home)
    qual_doc = consumer_installation.baseline_qualification(t.home)
    repo_root = str(Path(__file__).resolve().parents[1])
    probe = (
        "import builtins, json, os, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "blocked = {'amplifier_web.cli', 'amplifier_web.host.config', 'amplifier_web.deployment', "
        "'amplifier_web.session_files', 'yaml', 'filelock'}\n"
        "real_import = builtins.__import__\n"
        "def guard(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    if name in blocked or name.split('.')[0] in {'yaml', 'filelock'}:\n"
        "        raise AssertionError(f'early import: {name}')\n"
        "    mod = real_import(name, globals, locals, fromlist, level)\n"
        "    for bad in blocked:\n"
        "        if bad in sys.modules:\n"
        "            raise AssertionError(f'early transitive import: {bad} via {name}')\n"
        "    return mod\n"
        "builtins.__import__ = guard\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "folder = Path(sys.argv[2]).resolve()\n"
        "home = Path(sys.argv[3]).resolve()\n"
        "sys.prefix = str(folder / 'python')\n"
        "os.environ['AMPLIFIER_CONSUMER_BUNDLE'] = str(folder)\n"
        "os.environ['AMPLIFIER_CONSUMER_BUNDLE_SHA256'] = sys.argv[4]\n"
        "os.environ['AMPLIFIER_RUNTIME_IMMUTABLE'] = '1'\n"
        "from amplifier_web import consumer_updates, host_dependencies\n"
        "host_dependencies.prepare_environment()\n"
        "# Import consumer_installation cold under the guard, then run running_runtime.\n"
        "import amplifier_web.consumer_installation as ci\n"
        "inst = json.loads(sys.argv[5])\n"
        "qual_doc = json.loads(sys.argv[6])\n"
        "ci.record = lambda _home, **kw: inst\n"
        "ci.baseline_qualification = lambda _home: qual_doc\n"
        "consumer_updates.os = SimpleNamespace(name='nt', environ=os.environ)\n"
        "seen = []\n"
        "real_load = consumer_updates.load_runtime\n"
        "def record_load(*a, **kw):\n"
        "    seen.append(a[0])\n"
        "    return real_load(*a, **kw)\n"
        "consumer_updates.load_runtime = record_load\n"
        "rt = consumer_updates.running_runtime(home)\n"
        "assert rt is not None and len(seen) == 1\n"
        "for bad in blocked:\n"
        "    assert bad not in sys.modules, f'imported before inventory: {bad}'\n"
        "print('COLD_IMPORT_GUARD_OK', len(seen))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, '-B', '-I', '-c', probe, repo_root, str(folder), str(t.home),
         manifest_sha, json.dumps(inst), json.dumps(qual_doc)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    stdout, stderr = proc.communicate(timeout=30)
    assert proc.returncode == 0, f'stdout={stdout}\nstderr={stderr}'
    assert 'COLD_IMPORT_GUARD_OK 1' in stdout
