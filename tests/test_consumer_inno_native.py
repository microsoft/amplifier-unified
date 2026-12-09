"""Admission, provenance and no-replay contracts of actual hosted Inno tests."""
from contextlib import closing, contextmanager
from copy import deepcopy
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import ssl
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("inno_native_case", ROOT / "tests/fixtures/consumer_inno_native.py")
case = importlib.util.module_from_spec(spec)
spec.loader.exec_module(case)


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_both_native_targets_require_exact_public_selection(target):
    selection = {"target": target, "version": "0.142.0", "revision": "a" * 40}
    assert case.selected(selection) == selection


@pytest.mark.parametrize("change", [{"target": "linux-aarch64"}, {"revision": "main"}, {"version": "latest"}])
def test_inexact_selection_is_refused_before_account_creation(change):
    with pytest.raises(ValueError):
        case.selected({"target": "windows-aarch64", "version": "0.142.0", "revision": "a" * 40, **change})


def test_start_fresh_selects_only_an_exact_public_x64_application():
    selection = {"target": "windows-x86_64", "version": "0.142.0", "revision": "a" * 40,
                 "journey": "start-fresh"}
    assert case.selected(selection) == selection


@pytest.mark.parametrize("change", [
    {"journey": "reset"}, {"journey": None}, {"journey": True},
    {"target": "windows-aarch64", "journey": "start-fresh"},
])
def test_start_fresh_selection_refuses_unknown_journeys_and_unqualified_architecture(change):
    with pytest.raises(ValueError):
        case.selected({"target": "windows-x86_64", "version": "0.142.0", "revision": "a" * 40,
                       "journey": "start-fresh", **change})


def _account_journey(monkeypatch, tmp_path, *, journey, failed_phase=None):
    """Replace only hosted account effects; keep the real journey controller."""
    stage, exchange = tmp_path / "stage", tmp_path / "exchange"
    stage.mkdir()
    exchange.mkdir()
    prepared = {"target": "windows-x86_64", "version": "0.142.0", "revision": "a" * 40,
                "stage": str(stage), "exchange": str(exchange), "python": "runner-python"}
    if journey is not None:
        prepared["journey"] = journey
    events, saved = [], {}
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(case.account, "saved", lambda name: prepared if name == "prepared.json" else
                        {"user": "owned-standard-user"} if name == "ownership.json" else None)
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, json.loads(json.dumps(value))))
    monkeypatch.setattr(case.account, "create_signed_in_account", lambda *_:
                        (events.append("account") or ("owned-standard-user", "private-password", "S-owned", "viewer", 7)))
    monkeypatch.setattr(case.account, "sign_out", lambda user, viewer: events.append(("sign-out", user, viewer)))
    monkeypatch.setattr(case.sys, "getwindowsversion", lambda: SimpleNamespace(build=26100, product_type=3), raising=False)

    def phase(sid, program, phase, phase_stage, phase_exchange, *, timeout, fixture):
        events.append(("phase", phase, sid, program))
        assert (phase_stage, phase_exchange, fixture) == (stage, exchange, case.SELF)
        assert timeout > 0
        if journey == "start-fresh":
            assert not (stage / "connection.json").exists()
        return {"ok": phase != failed_phase, "python": "installed-python"}

    monkeypatch.setattr(case.account, "in_session", phase)
    return prepared, events, saved


def test_start_fresh_runs_only_install_and_reset_without_model_credential(tmp_path, monkeypatch):
    prepared, events, saved = _account_journey(monkeypatch, tmp_path, journey="start-fresh")
    original_write = Path.write_text

    def write(path, *args, **kwargs):
        assert path != Path(prepared["stage"]) / "connection.json", "Reset must never stage a model credential"
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    assert case.run() is True
    assert [event[1:] for event in events if isinstance(event, tuple) and event[0] == "phase"] == [
        ("fresh", "S-owned", "runner-python"), ("reset", "S-owned", "installed-python")]
    assert events[-1] == ("sign-out", "owned-standard-user", "viewer")
    assert saved["inno-result.json"]["privateCredentialRemoved"] is True
    assert not (Path(prepared["stage"]) / "connection.json").exists()


@pytest.mark.parametrize("failed_phase", ["fresh", "reset"])
def test_start_fresh_failure_keeps_original_phase_and_signs_out_without_replay(tmp_path, monkeypatch, failed_phase):
    prepared, events, saved = _account_journey(monkeypatch, tmp_path, journey="start-fresh", failed_phase=failed_phase)
    assert case.run() is False
    phases = [event[1] for event in events if isinstance(event, tuple) and event[0] == "phase"]
    assert phases == (["fresh"] if failed_phase == "fresh" else ["fresh", "reset"])
    assert saved["inno-result.json"][failed_phase]["ok"] is False
    assert saved["inno-result.json"]["privateCredentialRemoved"] is True
    assert events[-1] == ("sign-out", "owned-standard-user", "viewer")
    assert not (Path(prepared["stage"]) / "connection.json").exists()


@pytest.mark.parametrize("journey", [None, "install-repair"])
def test_default_install_repair_keeps_its_four_original_phases_and_key_cleanup(tmp_path, monkeypatch, journey):
    prepared, events, saved = _account_journey(monkeypatch, tmp_path, journey=journey)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "owned-test-only-value")
    assert case.run() is True
    assert [event[1:] for event in events if isinstance(event, tuple) and event[0] == "phase"] == [
        ("fresh", "S-owned", "runner-python"), ("seed", "S-owned", "installed-python"),
        ("repair", "S-owned", "runner-python"), ("retained", "S-owned", "installed-python")]
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
    assert not (Path(prepared["stage"]) / "connection.json").exists()
    assert saved["inno-result.json"]["privateCredentialRemoved"] is True
    assert "owned-test-only-value" not in json.dumps(saved)
    assert events[-1] == ("sign-out", "owned-standard-user", "viewer")


@pytest.mark.parametrize("unexpected", ["environment-key", "connection-file"])
def test_start_fresh_refuses_a_model_credential_before_account_or_task_effect(tmp_path, monkeypatch, unexpected):
    prepared, events, saved = _account_journey(monkeypatch, tmp_path, journey="start-fresh")
    connection = Path(prepared["stage"]) / "connection.json"
    if unexpected == "environment-key":
        monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "unexpected-fixture-value")
    else:
        connection.write_text("preserve unrelated original")
    with pytest.raises(AssertionError, match="model credential|model connection"):
        case.run()
    assert events == [] and saved == {}
    if unexpected == "connection-file":
        assert connection.read_text() == "preserve unrelated original"


def _reset_original(monkeypatch, tmp_path, *, receipt_change=None):
    """Small original bytes exercise provenance refusal without running a compiler."""
    source, owner, original = tmp_path / "source", tmp_path / "owner", tmp_path / "original"
    source.mkdir()
    owner.mkdir()
    artifact = original / "online-bootstrap"
    artifact.mkdir(parents=True)
    for name in {case.SELF, *case.account.FILES, "tests/fixtures/consumer_api_model.py"}:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture source only")
    bootstrap, executable = b"original bootstrap", b"original native shell"
    binding = {**case.RESET_INSTALLER, "bootstrapSha256": hashlib.sha256(bootstrap).hexdigest(),
               "sha256": hashlib.sha256(executable).hexdigest(), "bytes": len(executable)}
    compiled = {"compiled": True, "target": "windows-x86_64", "source": binding["source"],
                "version": binding["version"], "bootstrapSha256": binding["bootstrapSha256"],
                "sha256": binding["sha256"], "signed": False, "nativeInstallQualified": False}
    compiled.update(receipt_change or {})
    receipt = json.dumps(compiled).encode()
    binding["receiptSha256"] = hashlib.sha256(receipt).hexdigest()
    (artifact / "amplifier-unified-bootstrap.pyz").write_bytes(bootstrap)
    (artifact / "windows-x86_64-receipt.json").write_bytes(receipt)
    (artifact / ("AmplifierSetup-" + binding["version"] + "-windows-x86_64.exe")).write_bytes(executable)
    stage, exchange, evidence = tmp_path / "stage", tmp_path / "exchange", tmp_path / "evidence"
    saved = {}
    monkeypatch.setattr(case, "ROOT", source)
    monkeypatch.setattr(case, "RESET_INSTALLER", binding)
    monkeypatch.setattr(case.account, "folders", lambda: (stage, exchange))
    monkeypatch.setattr(case.account, "evidence", lambda: evidence)
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "execute", lambda *args, **kwargs: pytest.fail("Reset rebuilt an installer"))
    monkeypatch.setattr(case.subprocess, "check_output", lambda argv, *, cwd, text:
                        binding["source"] if Path(cwd) == owner else "b" * 40)
    args = SimpleNamespace(target="windows-x86_64", version="0.142.2", revision="a" * 40,
                           journey="start-fresh", bootstrap_owner=owner, original=original, compiler="unused")
    return args, binding, artifact, saved


def test_start_fresh_reuses_original_shell_but_binds_independent_public_application(tmp_path, monkeypatch):
    args, binding, artifact, saved = _reset_original(monkeypatch, tmp_path)
    assert case.prepare(args) is True
    prepared = saved["prepared.json"]
    assert prepared["version"] == "0.142.2" and prepared["revision"] == "a" * 40
    assert prepared["bootstrapSource"] == binding["source"]
    assert prepared["fixtureSource"] == "b" * 40
    assert prepared["installerSha256"] == binding["sha256"]
    assert Path(prepared["installer"]).read_bytes() == (artifact / Path(prepared["installer"]).name).read_bytes()
    assert saved["inno-compiled.json"]["signed"] is False
    assert saved["inno-compiled.json"]["nativeInstallQualified"] is False


@pytest.mark.parametrize("member", ["bootstrap", "receipt", "executable", "size"])
def test_start_fresh_refuses_changed_original_bytes_before_account_or_installer(tmp_path, monkeypatch, member):
    args, binding, artifact, saved = _reset_original(monkeypatch, tmp_path)
    if member == "size":
        binding["bytes"] += 1
    else:
        name = {"bootstrap": "amplifier-unified-bootstrap.pyz", "receipt": "windows-x86_64-receipt.json",
                "executable": "AmplifierSetup-" + binding["version"] + "-windows-x86_64.exe"}[member]
        with (artifact / name).open("ab") as stream:
            stream.write(b"changed")
    with pytest.raises(AssertionError):
        case.prepare(args)
    assert saved == {}


@pytest.mark.parametrize("change", [
    {"compiled": False}, {"target": "windows-aarch64"}, {"source": "c" * 40},
    {"version": "0.142.1"}, {"signed": True}, {"nativeInstallQualified": True},
    {"bootstrapSha256": "0" * 64},
])
def test_start_fresh_refuses_wrong_original_identity_or_expanded_qualification(tmp_path, monkeypatch, change):
    args, _, _, saved = _reset_original(monkeypatch, tmp_path, receipt_change=change)
    with pytest.raises(AssertionError):
        case.prepare(args)
    assert saved == {}


def test_failure_retains_location_without_arbitrary_private_message():
    try:
        raise ValueError("private secret and provider response")
    except ValueError as error:
        value = case.failure(error)
    assert value["errorType"] == "ValueError"
    assert value["frames"][-1]["function"] == "test_failure_retains_location_without_arbitrary_private_message"
    assert "secret" not in json.dumps(value) and "provider response" not in json.dumps(value)


def test_failure_retains_only_closed_certificate_facts_from_bounded_causes():
    errors = [RuntimeError("PRIVATE") for _ in range(5)]
    for index, error in enumerate(errors):
        error.certificate_query = {"category": "process-exit", "exitCode": 1,
            "diagnostic": {"stage": "load-provider", "category": "object-not-found",
                           "code": "drive-not-found", "message": "PRIVATE"}, "stderr": "PRIVATE"}
        error.__cause__ = errors[(index + 1) % len(errors)]
    value = case.failure(errors[0])
    assert [row["causeDepth"] for row in value["certificateQueries"]] == list(range(4))
    assert all(row["diagnostic"] == {"stage": "load-provider", "category": "object-not-found",
                                     "code": "drive-not-found"} for row in value["certificateQueries"])
    errors[0].__cause__ = errors[0]
    assert len(case.failure(errors[0])["certificateQueries"]) == 1
    assert "PRIVATE" not in json.dumps(value)


@pytest.mark.parametrize("route", ["seed", "retained", "reset"])
@pytest.mark.parametrize("collection_failure", [False, True])
def test_failed_current_launch_keeps_original_and_never_reaches_journey_effects(
        tmp_path, monkeypatch, route, collection_failure):
    from amplifier_web import windows_consumer, windows_consumer_payload
    root, home = tmp_path / "install", tmp_path / "home"
    original, events = RuntimeError("PRIVATE original"), []
    steps = SimpleNamespace(report={}, save=lambda: events.append("save"))
    prepared = {"journey": "start-fresh", "installerOrigin": case.RESET_INSTALLER,
                "version": "0.142.0", "revision": "a" * 40, "target": "windows-x86_64"}
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(case, "bound_host", lambda _: (root, {"home": home}))
    monkeypatch.setattr(windows_consumer_payload, "qualification", lambda _: b"qualified original")
    monkeypatch.setattr(case.api, "Host", lambda _: pytest.fail("A failed start reached health/trust/model/Reset"))

    async def launch(value, *, open_browser):
        assert value == root and open_browser is False
        events.append("launch")
        raise original

    def output(value, *, projected):
        assert value == home and projected is True
        events.append("logs")
        if collection_failure:
            raise PermissionError("PRIVATE collection")
        return {"status": "observed", "scope": "retained evidence only", "logs": {"host": {"status": "absent"}}}

    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(case.account, "host_output", output)
    with pytest.raises(RuntimeError) as raised:
        if route == "reset":
            case.reset(tmp_path, tmp_path, prepared, steps)
        else:
            case.model(tmp_path, tmp_path, route, prepared, steps)
    assert raised.value is original
    assert [event for event in events if event != "save"] == ["launch", "logs"]
    assert steps.report["afterFailedStart"]["status"] == ("unavailable" if collection_failure else "observed")
    assert "PRIVATE" not in json.dumps(steps.report)


def test_successful_start_collects_no_failure_logs(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer
    expected, events = {"ok": True}, []

    async def launch(root, *, open_browser):
        events.append((root, open_browser))
        return expected

    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(case.account, "host_output", lambda *a, **k: pytest.fail("Successful start read logs"))
    steps = SimpleNamespace(report={}, save=lambda: pytest.fail("Successful start wrote failure evidence"))
    assert case.start(tmp_path, {"home": tmp_path}, steps) is expected
    assert events == [(tmp_path, False)] and steps.report == {}


def test_failure_evidence_save_cannot_replace_original_start_error(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer
    original = RuntimeError("PRIVATE original")

    async def launch(*args, **kwargs):
        raise original

    def save():
        raise OSError("PRIVATE evidence write")

    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(case.account, "host_output", lambda *a, **k: {"status": "observed"})
    with pytest.raises(RuntimeError) as raised:
        case.start(tmp_path, {"home": tmp_path}, SimpleNamespace(report={}, save=save))
    assert raised.value is original


def test_uncertain_action_has_one_saved_id_and_is_never_replayed(tmp_path, monkeypatch):
    calls = []
    def request(*args):
        calls.append(args)
        raise TimeoutError("Response lost after admission")
    host = SimpleNamespace(command=lambda identity: (False, None), http=request)
    ledger, path = {"case": "owned", "actions": {}}, tmp_path / "ledger.json"
    monkeypatch.setattr(case, "healthy", lambda *args: None)
    with pytest.raises(TimeoutError):
        case.post(host, {}, ledger, path, "provider", "providers.save", {"apiKey": "test-secret"})
    reopened = json.loads(path.read_text())
    with pytest.raises(AssertionError, match="cannot be replayed"):
        case.post(host, {}, reopened, path, "provider", "providers.save", {"apiKey": "test-secret"})
    assert len(calls) == 1
    assert "test-secret" not in path.read_text() and "apiKey" not in path.read_text()


def test_received_action_is_observed_without_duplicate_post(tmp_path):
    receipt = {"accepted": True, "sessionId": "owned"}
    host = SimpleNamespace(command=lambda identity: (True, receipt), http=lambda *args: pytest.fail("replayed"))
    assert case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {}) == receipt


def test_missing_receipt_never_counts_as_success(tmp_path):
    host = SimpleNamespace(command=lambda identity: (True, None), http=lambda *args: pytest.fail("replayed"))
    with pytest.raises(RuntimeError, match="no accepted receipt"):
        case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {})


def test_windows_identity_read_uses_existing_private_owner(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    events = []
    @contextmanager
    def directory(path, *, owned_root, create):
        events.append((path, owned_root, create))
        yield SimpleNamespace(read_private=lambda name, *, limit: (name, limit))
    monkeypatch.setattr(windows_files, "directory", directory)
    # Replace only the helper's os reference, never os.name process-wide.
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    value = case.api.read(tmp_path / "control-token", secret=True)
    assert value == ("control-token", 1024 * 1024)
    assert events == [(tmp_path, tmp_path, False)]


def test_identity_reader_obeys_the_real_windows_private_read_limit(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    # Use the actual owner's read_private argument check, then replace only
    # native handle operations. A permissive fake would miss the observed bug.
    owned = object.__new__(windows_files.PinnedDirectory)
    events = []
    owned._check = lambda: events.append("pinned")
    owned._existing = lambda name: 73
    owned._api = SimpleNamespace(read=lambda handle, *, limit: b"private bytes", close=events.append)
    @contextmanager
    def directory(*args, **kwargs):
        yield owned
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    with pytest.raises(ValueError, match="1 MiB"):
        owned.read_private("leaf.crt", limit=case.api.LIMIT)
    assert case.api.read(tmp_path / "leaf.crt") == b"private bytes"
    assert events == ["pinned", 73]


def test_windows_private_refusal_is_not_a_plain_file_read_fallback(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    @contextmanager
    def refused(*args, **kwargs):
        raise PermissionError("not private")
        yield
    monkeypatch.setattr(windows_files, "directory", refused)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    path = tmp_path / "control-token"
    path.write_text("must-not-be-read")
    with pytest.raises(PermissionError):
        case.api.read(path, secret=True)


def test_actual_inno_has_no_source_install_substitute(tmp_path, monkeypatch):
    root, installer = tmp_path / "Amplifier", tmp_path / "original.exe"
    installer.write_bytes(b"original fixture bytes")
    calls = []
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    def run(command, **kwargs):
        calls.append((command, kwargs))
        (root / "host/python").mkdir(parents=True)
        (root / "host/python/python.exe").write_bytes(b"native Python")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(case.subprocess, "run", run)
    value = case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer), "installerSha256": case.sha(installer)})
    assert value["ok"]
    assert calls[0][0] == [str(installer), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOOPEN", "/NOSTART"]
    assert len(calls) == 1 and calls[0][1]["timeout"] == 1200


def test_changed_executable_cannot_run(tmp_path, monkeypatch):
    installer = tmp_path / "original.exe"
    installer.write_bytes(b"changed")
    monkeypatch.setattr(case.account, "installation_folder", lambda: tmp_path / "not-installed")
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: pytest.fail("changed executable ran"))
    with pytest.raises(AssertionError, match="installer changed"):
        case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer), "installerSha256": "0" * 64})


def test_online_lane_is_opt_in_and_only_one_step_receives_model_key():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["online-installer"]
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && inputs.online_installer && !inputs.task_entry_only }}"
    assert job["runs-on"] == "${{ inputs.target == 'windows-aarch64' && 'windows-11-arm' || 'windows-2025' }}"
    assert job["env"][case.account.OPT_IN] == "1"
    keys = [(index, step) for index, step in enumerate(job["steps"])
            if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(keys) == 1
    index, step = keys[0]
    assert step["if"] == "${{ inputs.online_journey != 'start-fresh' }}"
    assert step["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run"
    cleanup, upload = job["steps"][index + 1:]
    assert cleanup["if"] == upload["if"] == "always()"
    assert not cleanup.get("env") and not upload.get("env")
    assert upload["with"]["path"] == "${{ runner.temp }}/standard-account-evidence/"
    assert all("continue-on-error" not in step for step in job["steps"])


def test_start_fresh_workflow_reuses_the_bound_original_without_a_key_or_new_job():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["jobs"]) == {"windows-standard-account", "portable-checks", "online-installer", "arm-task-entry"}
    choice = workflow["on"]["workflow_dispatch"]["inputs"]["online_journey"]
    assert choice["type"] == "choice" and choice["default"] == "install-repair"
    assert choice["options"] == ["install-repair", "start-fresh"]
    job = workflow["jobs"]["online-installer"]
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in job["env"]
    guard = next(step for step in job["steps"] if step.get("name") == "Admit the exact installed journey before preparation")
    assert "$env:JOURNEY -eq 'start-fresh'" in guard["run"]
    assert "$env:TARGET -ne 'windows-x86_64'" in guard["run"]
    reset = next(step for step in job["steps"] if step.get("name") == "One installed signed-in Start fresh without inference")
    assert reset["if"] == "${{ inputs.online_journey == 'start-fresh' }}"
    assert not reset.get("env") and "secrets." not in reset["run"]
    assert reset["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run"
    assert case.RESET_INSTALLER == {
        "run": 47366488826, "attempt": 1, "artifact": 15856674567,
        "source": "d3e7167a2e0d2e80c2e40ba1722fd4cfcd321ebe", "version": "0.142.0",
        "bootstrapSha256": "25d0cd5d7808edfa2cb8c5645e6727858cee91dddff332202fd02b2d30141430",
        "sha256": "1eb19dac3e3d8c7c290e84802e1c3eb506e6d71c9928d22549f0cea1ddb46194",
        "bytes": 2582208,
        "receiptSha256": "19b0e4739a0e3baa7ef6f7edca9483ad4d43df4013a060c7ddd0b173a4c7bbe5",
    }
    source = next(step for step in job["steps"] if step.get("with", {}).get("path") == ".bootstrap-owner")
    assert case.RESET_INSTALLER["source"] in source["with"]["ref"]
    assert case.BOOTSTRAP_SOURCE in source["with"]["ref"]
    original = next(step for step in job["steps"] if step.get("name") == "Read the original shared bootstrap producer identity")
    for fact in (str(case.RESET_INSTALLER["run"]), str(case.RESET_INSTALLER["artifact"]),
                 case.RESET_INSTALLER["source"], "$run.run_attempt -ne 1", "$run.conclusion -ne 'success'",
                 "$run.path -ne '.github/workflows/windows-private-shell.yml'", "$artifact.expired",
                 "$artifact.workflow_run.head_sha -ne $run.head_sha",
                 "sha256:ad436e39ab2c59246a96ac2102c89e01c781ceed43dbdeeceed96501539b112a"):
        assert fact in original["run"]
    downloads = [step for step in job["steps"] if "actions/download-artifact@" in step.get("uses", "")]
    assert len(downloads) == 2
    bound = next(step for step in downloads if step["if"] == reset["if"])
    assert bound["with"]["run-id"] == str(case.RESET_INSTALLER["run"])
    assert bound["with"]["artifact-ids"] == str(case.RESET_INSTALLER["artifact"])
    assert bound["with"]["merge-multiple"] == "true"
    legacy = next(step for step in downloads if step is not bound)
    assert legacy["with"]["run-id"] == "46871138583"
    assert legacy["with"]["name"] == "online-bootstrap"


def _local_tls(home, config):
    from amplifier_web import tls
    config = tls.setup_local_ca(home, config)
    directory = tls.tls_dir(home)
    client = ssl.create_default_context(cafile=str(directory / "ca.crt"))
    leaf = case.api.digest(ssl.PEM_cert_to_DER_cert((directory / "leaf.crt").read_text()))
    return tls.ssl_context(home, config), client, leaf, config


@pytest.mark.skipif(sys.platform == "win32", reason="Portable HTTPS protocol proof; native ownership has its own hosted cases")
@pytest.mark.parametrize("hostname", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("seed_retained_view", [False, True], ids=["reset-outcome", "preview-view"])
def test_real_cookie_http_reset_requires_shared_consent_and_returns_only_original_outcome(
    tmp_path, monkeypatch, hostname, seed_retained_view
):
    """Real application handlers, TLS, signed cookie and Reset; no fabricated UI source."""
    from aiohttp import Fingerprint
    from aiohttp.test_utils import TestServer, unused_port
    from amplifier_web import auth, browser_entry, deployment
    from amplifier_web.host import config
    from amplifier_web.server import create_app
    from test_service import Runtime

    root = tmp_path / "owned"
    root.mkdir(mode=0o700)
    account, home, shared, workspace = (root / name for name in ("account", "app", "shared", "workspace"))
    for folder in (account, home, shared, workspace):
        folder.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(account))
    monkeypatch.setenv("USERPROFILE", str(account))
    monkeypatch.setenv("AMPLIFIER_HOME", str(shared))
    monkeypatch.setattr(config, "_KEY_FILE_VALUES", {})
    port = unused_port()
    origin = f"https://{hostname}:{port}"
    server_tls, client_tls, leaf, server_config = _local_tls(home, deployment.load_server_config(
        home, overrides={"port": port, "bind": ["127.0.0.1"], "public_origins": [origin]}))

    async def exercise():
        app = await create_app(home, workspace=workspace, runtime=Runtime(), voice=False,
                               preload_providers=False, background_updates=False, background_work=False,
                               server_config=server_config)
        # Substitute only native identity/private-reader boundaries on Linux.
        # Canonical origin selection, owner admission, real pinned TLS, grant,
        # CSRF/session generation and every admission/effect handler run.
        app["browser_entry"] = browser_entry.GrantStore()
        monkeypatch.setattr(browser_entry, "is_windows", lambda: True)
        monkeypatch.setattr(browser_entry, "current_owner_sid", lambda: "S-owned-protocol-test")
        monkeypatch.setattr(browser_entry, "_control_token", lambda *_: app["control_token"])
        monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *_:
                            ([f"https://127.0.0.1:{port}/api/health"], Fingerprint(bytes.fromhex(leaf))))
        server = TestServer(app, scheme="https", host="127.0.0.1", port=port)
        try:
            await server.start_server(ssl=server_tls)
            host = SimpleNamespace(home=home, port=server.port, context=client_tls, leaf=leaf,
                                   database=lambda: sqlite3.connect(home / "app.sqlite3"))

            def command(identity):
                with host.database() as db:
                    row = db.execute("SELECT receipt FROM commands WHERE id=?", (identity,)).fetchone()
                    return (True, json.loads(row[0]) if row[0] else None) if row else (False, None)

            host.command = command
            browser = case.ResetBrowser(host, "owned-http-reset")
            wrong_host = "localhost" if hostname == "127.0.0.1" else "127.0.0.2"
            with monkeypatch.context() as refusal:
                refusal.setattr(browser_entry, "current_owner_sid", lambda:
                                pytest.fail("Wrong browser origin reached credential lookup"))
                with pytest.raises(browser_entry.BrowserEntryUnavailable, match="HTTPS loopback origin"):
                    await browser_entry.owner_browser_url(home, server_config,
                                                          browser_origin=f"https://{wrong_host}:{port}")
            ticket = await browser_entry.owner_browser_url(home, server_config, browser_origin=browser.origin)
            assert browser.origin == origin and ticket.startswith(origin + "/login#ticket=")
            await asyncio.to_thread(browser.signin, ticket)
            assert auth.valid_session(app, browser.cookies[auth.SESSION_COOKIE].value)
            attached = await asyncio.to_thread(browser.attach)
            assert attached["clientId"] == browser.client_id
            with pytest.raises(AssertionError, match="attach twice"):
                await asyncio.to_thread(browser.attach)
            ledger, path = {"case": "protocol", "actions": {}}, root / "ledger.json"
            identity = auth.data_identity(home)
            def saved_view():
                with closing(host.database()) as db:
                    return json.loads(db.execute("SELECT value FROM client_views WHERE id=?",
                                                 (browser.client_id,)).fetchone()[0])

            if seed_retained_view:
                session = "46b36613-1da8-4a12-996c-978d3bd54417"
                async def seed(step, action, args):
                    return await asyncio.to_thread(case.reset_action, browser, host, ledger, path,
                                                   step, action, args)
                await seed("create", "session.create", {"id": session, "title": "Installed Start fresh verification",
                    "bundle": "work", "select": False, "location": {"kind": "managed"}})
                await seed("naming", "session.naming", {"id": session, "automatic": False})
                await seed("stop", "conversation.stop", {"sessionId": session})
                row = case.api.Host.session(host, session)
                await seed("held", "conversation.send", {"sessionId": session, "deliveryMode": "after_turn",
                    "text": "Keep this fixture input held; never run it.",
                    "expectedInterruptionRevision": row["interruptionRevision"]})
                await seed("draft", "view.update", {"sessionId": session,
                    "patch": {"draft": "Retain this unsent fixture draft."}})
                await seed("voice", "settings.update", {"patch": {"voiceName": "sage", "voiceInterruptions": False}})
                before_view = saved_view()
                before_session = case.api.Host.session(host, session)
                assert before_session["queuedMessages"]["status"] == "held"
                assert not before_session.get("messages") and not before_session.get("collaborationGeneration")
            await asyncio.to_thread(case.reset_action, browser, host, ledger, path, "preview", "maintenance.reset",
                                    {"parts": ["cleanStart"], "sharedHome": False}, management=True)
            if seed_retained_view:
                before_detail = saved_view()
            refused = await asyncio.to_thread(browser.detail_preview)
            assert refused["allowed"] is False and refused["requiresSharedHomeConsent"] is True
            assert refused["sharedScope"]["path"] == str(shared)
            assert "confirmationToken" not in refused and "operationId" not in refused
            if seed_retained_view:
                after_detail = saved_view()
                projected_view = deepcopy(app["service"].clients.records[browser.client_id])
            await asyncio.to_thread(case.reset_action, browser, host, ledger, path,
                                    "shared-preview" if seed_retained_view else "consent", "maintenance.reset",
                                    {"parts": ["cleanStart"], "sharedHome": True}, management=True)
            shown = await asyncio.to_thread(browser.detail_preview)
            assert shown["allowed"] is True and shown["sharedHome"] is True
            assert shown["requiresSharedHomeConsent"] is False
            if seed_retained_view:
                after_view = saved_view()
                evidence = {"before": before_view, "beforeDetail": before_detail,
                            "afterDetail": after_detail, "projected": projected_view, "after": after_view,
                            "actions": ledger["actions"]}
                (tmp_path / "view-reproduction.json").write_text(json.dumps(evidence, indent=2))
                assert before_detail == after_detail == before_view
                assert after_view == before_view
                assert case.api.Host.session(host, session) == before_session
                assert list(ledger["actions"]) == ["create", "naming", "stop", "held", "draft", "voice",
                                                   "preview", "shared-preview"]
                assert all(value["phase"] == "accepted" for value in ledger["actions"].values())
            operation, token = shown["operationId"], shown["confirmationToken"]
            await asyncio.to_thread(case.reset_action, browser, host, ledger, path, "apply", "maintenance.reset",
                {"parts": ["cleanStart"], "sharedHome": True, "apply": True, "confirmation": "RESET",
                 "operationId": operation, "confirmationToken": token}, management=True)
            result_path = "/api/maintenance/reset-result/" + operation
            proof = {"X-Amplifier-Client": browser.client_id, "X-Amplifier-Reset-Token": token}
            status, headers, raw = await asyncio.to_thread(browser.request, "GET", result_path,
                                                          headers=proof, use_cookie=False)
            assert status == 200 and json.loads(raw) == {"operationId": operation, "scope": "cleanStart", "phase": "ready"}
            assert dict((key.lower(), value) for key, value in headers)["cache-control"] == "no-store"
            assert not any(key.lower() == "set-cookie" for key, _ in headers)
            assert (await asyncio.to_thread(browser.request, "GET", "/api/state"))[0] == 401
            assert (await asyncio.to_thread(browser.request, "GET", "/api/state", headers=proof, use_cookie=False))[0] == 401
            for changed in ({**proof, "X-Amplifier-Client": "another-client"},
                            {**proof, "X-Amplifier-Reset-Token": "0" * 32}):
                assert (await asyncio.to_thread(browser.request, "GET", result_path, headers=changed, use_cookie=False))[0] == 404
            assert auth.data_identity(home) == identity
            assert app["service"].clients.records.keys() == {browser.client_id}
            if seed_retained_view:
                assert saved_view() == before_view
                assert case.api.Host.session(host, session) == before_session
                assert list(ledger["actions"])[-1] == "apply" and len(ledger["actions"]) == 9
            assert token not in path.read_text() and ticket not in path.read_text()
            assert parse_qs(urlsplit(ticket).fragment)["ticket"][0] not in path.read_text()
            assert auth.SESSION_COOKIE not in path.read_text()
        finally:
            await server.close()
            if not app["service"].closed:
                await app["service"].close()

    asyncio.run(exercise())


def test_reset_action_saves_original_intent_before_post_and_never_replays_uncertainty(tmp_path):
    ledger, path = {"case": "lost-response", "actions": {}}, tmp_path / "reset-ledger.json"
    host = SimpleNamespace(command=lambda identity: (False, None))
    calls = []

    def lost(action, args, identity):
        saved = json.loads(path.read_text())
        assert saved["actions"]["apply"] == {"id": identity, "action": action, "phase": "issued"}
        assert "confirmationToken" not in path.read_text()
        calls.append(identity)
        raise TimeoutError("Response lost after the original admission")

    browser = SimpleNamespace(action=lost)
    with pytest.raises(TimeoutError):
        case.reset_action(browser, host, ledger, path, "apply", "maintenance.reset", {"confirmationToken": "private-proof"})
    with pytest.raises(AssertionError, match="cannot be replayed"):
        case.reset_action(browser, host, json.loads(path.read_text()), path, "apply", "maintenance.reset", {})
    assert calls == ["inno-reset-lost-response-apply"]


@pytest.mark.parametrize("change", [{"id": "other-client"}, {"hostInstanceId": "other-host"}, None])
def test_reset_attach_refuses_an_unbound_initial_browser_snapshot(tmp_path, monkeypatch, change):
    from amplifier_web import consumer_network
    monkeypatch.setattr(consumer_network, "existing_network", lambda *_: {"origin": "https://127.0.0.1:8941"})
    browser = case.ResetBrowser(SimpleNamespace(home=tmp_path, port=8941), "original-client")
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path))
        if method == "POST":
            assert path == "/api/clients/attach" and not browser.attached
            return {"clientId": browser.client_id, "protocolVersion": 1,
                    "hostInstanceId": "original-host", "historyScope": "original-history"}
        assert method == "GET" and path == "/api/state" and browser.attached
        return {"client": None if change is None else
                {"id": browser.client_id, "hostInstanceId": "original-host", **change}}

    monkeypatch.setattr(browser, "json", request)
    with pytest.raises(AssertionError, match="original attached browser baseline"):
        browser.attach()
    assert calls == [("POST", "/api/clients/attach"), ("GET", "/api/state")]
    with pytest.raises(AssertionError, match="attach twice"):
        browser.attach()
    assert len(calls) == 2


@pytest.mark.parametrize("receipt", [None, {"accepted": True}])
def test_reset_action_never_reissues_an_existing_owner_record(tmp_path, receipt):
    host = SimpleNamespace(command=lambda identity: (True, receipt))
    browser = SimpleNamespace(action=lambda *_: pytest.fail("Original command replayed"))
    with pytest.raises(AssertionError, match="cannot be replayed"):
        case.reset_action(browser, host, {"case": "existing", "actions": {}}, tmp_path / "ledger", "apply",
                          "maintenance.reset", {})
    assert not (tmp_path / "ledger").exists()


@pytest.mark.parametrize("origin,hostname,authority", [
    ("https://127.0.0.1:8941", "127.0.0.1", "127.0.0.1:8941"),
    ("https://localhost:8941", "localhost", "localhost:8941"),
    ("https://[::1]:8941", "::1", "[::1]:8941"),
])
def test_reset_uses_one_saved_origin_for_connection_headers_and_ticket(tmp_path, monkeypatch, origin, hostname, authority):
    selected, sent = [], []
    certificate = b"original pinned leaf"
    monkeypatch.setattr("amplifier_web.consumer_network.existing_network", lambda home:
                        selected.append(home) or {"origin": origin})

    def connection(host, port, **kwargs):
        assert (host, port) == (hostname, 8941)
        return SimpleNamespace(connect=lambda: None,
            sock=SimpleNamespace(getpeercert=lambda **_: certificate),
            request=lambda *args, **kwargs: sent.append((args, kwargs)), close=lambda: None,
            getresponse=lambda: SimpleNamespace(status=200, read=lambda _: b"{}", getheaders=lambda: []))

    monkeypatch.setattr(case.http.client, "HTTPSConnection", connection)
    host = SimpleNamespace(home=tmp_path, port=8941, context=object(), leaf=case.api.digest(certificate))
    browser = case.ResetBrowser(host, "owned-browser")
    assert browser.json("GET", "/api/state") == {}
    assert selected == [tmp_path] and browser.origin == origin
    assert sent[0][1]["headers"]["Host"] == authority
    assert sent[0][1]["headers"]["Origin"] == origin
    with pytest.raises(AssertionError, match="original installed owner browser ticket"):
        browser.signin("https://127.0.0.1:8942/login#ticket=" + "t" * 43)
    assert len(sent) == 1  # A foreign ticket never starts sign-in.


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8941", "https://elsewhere.invalid:8941", "https://127.0.0.2:8941",
    "https://localhost:8942", "https://localhost:8941/", "https://owner@localhost:8941",
    "https://localhost:8941?another-origin=true",
])
def test_reset_refuses_a_nonlocal_or_mismatched_saved_origin_before_connecting(tmp_path, monkeypatch, origin):
    monkeypatch.setattr("amplifier_web.consumer_network.existing_network", lambda _: {"origin": origin})
    monkeypatch.setattr(case.http.client, "HTTPSConnection", lambda *a, **k: pytest.fail("Invalid origin connected"))
    with pytest.raises((AssertionError, ValueError)):
        case.ResetBrowser(SimpleNamespace(home=tmp_path, port=8941), "owned-browser")


@pytest.mark.parametrize("path,headers", [
    ("https://elsewhere.invalid/api/state", {}), ("//elsewhere.invalid/api/state", {}),
    ("/api/state#fragment", {}), ("/api/state\r\nInjected: value", {}),
    ("/api/state", {"Authorization": "Bearer unrelated"}),
    ("/api/state", {"Cookie": "unrelated=value"}),
    ("/api/state", {"Host": "elsewhere.invalid"}),
    ("/api/state", {"Origin": "https://elsewhere.invalid"}),
])
def test_reset_transport_refuses_foreign_routes_and_credentials_before_connecting(tmp_path, monkeypatch, path, headers):
    monkeypatch.setattr(case.http.client, "HTTPSConnection", lambda *a, **k: pytest.fail("Connected before admission"))
    monkeypatch.setattr("amplifier_web.consumer_network.existing_network", lambda _:
                        {"origin": "https://localhost:8941"})
    browser = case.ResetBrowser(SimpleNamespace(home=tmp_path, port=8941), "owned-browser")
    with pytest.raises(AssertionError):
        browser.request("GET", path, headers=headers)


@pytest.mark.parametrize("fault", ["leaf", "oversize", "redirect", "status", "non-object"])
def test_reset_transport_refusals_close_once_without_redirect_or_retry(tmp_path, monkeypatch, fault):
    events = []
    certificate = b"test-only leaf"
    response = SimpleNamespace(
        status=303 if fault == "redirect" else 500 if fault == "status" else 200,
        getheaders=lambda: [("Location", "https://elsewhere.invalid/")],
        read=lambda bound: events.append(("read", bound)) or
             (b"x" * bound if fault == "oversize" else b"[]" if fault == "non-object" else b"{}"))

    def connection(*args, **kwargs):
        events.append("connection")
        return SimpleNamespace(connect=lambda: events.append("connect"),
            sock=SimpleNamespace(getpeercert=lambda **_: certificate),
            request=lambda *a, **k: events.append("request"), getresponse=lambda: response,
            close=lambda: events.append("close"))

    monkeypatch.setattr(case.http.client, "HTTPSConnection", connection)
    monkeypatch.setattr("amplifier_web.consumer_network.existing_network", lambda _:
                        {"origin": "https://localhost:8941"})
    host = SimpleNamespace(home=tmp_path, port=8941, context=object(),
                           leaf="wrong" if fault == "leaf" else case.api.digest(certificate))
    browser = case.ResetBrowser(host, "owned-browser")
    with pytest.raises(AssertionError):
        browser.json("GET", "/api/state")
    assert events.count("connection") == events.count("close") == 1
    assert events.count("request") == (0 if fault == "leaf" else 1)
    assert events[-1] == "close"


def _reset_phase(monkeypatch, tmp_path, *, fault=None, preview_fault=None):
    """Real controller/ledger with isolated effects; portable, not native proof."""
    from amplifier_web import browser_entry, deployment, windows_consumer, windows_installation
    from amplifier_web import windows_consumer_payload

    root, stage, exchange = (tmp_path / name for name in ("root", "stage", "exchange"))
    for folder in (root, stage, exchange):
        folder.mkdir()
    paths = {name: root / name for name in ("home", "shared", "workspace")}
    prepared = {"journey": "start-fresh", "installerOrigin": case.RESET_INSTALLER,
                "version": "0.142.2", "revision": "a" * 40, "target": "windows-x86_64"}
    row = {"interruptionRevision": 1, "queuedMessages": {"status": "held", "items": ["kept"]},
           "messages": [], "collaborationGeneration": None}
    defaults = {"session": row, "view": {"draft": "kept"}, "settings": {"voiceName": "default", "appearance": "kept"},
                "shared": {"voice": {"custom": "kept"}, "bundle": {"custom": "kept"}, "config": {}},
                "tls": "same-certificate", "control": "same-control", "task": "same-task",
                "payload": "same-payload", "paths": {key: str(value) for key, value in paths.items()},
                "dataIdentity": "same-data", "server": "same-server", "sessionSecret": "same-secret"}
    before = deepcopy(defaults)
    before["settings"].update(voiceName="sage", voiceInterruptions=False)
    before["shared"]["voice"].update(voice="sage", interruptions=False)
    before["shared"]["bundle"]["active"] = "owned-choice"
    after = deepcopy(defaults)
    if fault == "held-input":
        after["session"]["queuedMessages"]["items"] = []
    elif fault == "tls":
        after["tls"] = "changed"
    elif fault == "unrelated-setting":
        after["settings"]["appearance"] = "changed"
    elif fault == "unrelated-shared":
        after["shared"]["voice"]["custom"] = "changed"
    previews = [deepcopy(before), deepcopy(before)]
    if preview_fault:
        phase, scope = preview_fault
        previews[phase][scope] = "private-changed-preview-value"
    snapshots = iter((defaults, before, *previews, after))
    actions, events, saved = [], [], []
    host = SimpleNamespace(home=paths["home"], command=lambda _: (False, None), session=lambda _: deepcopy(row))
    health = {"app": "amplifier", "version": prepared["version"], "revision": prepared["revision"],
              "dataIdentity": "same-data", "instanceId": "same-instance"}
    steps = SimpleNamespace(report={})
    steps.save = lambda: saved.append(deepcopy(steps.report))
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(case, "bound_host", lambda _: (root, paths))
    monkeypatch.setattr(windows_consumer_payload, "qualification", lambda _: {"qualified": True})

    async def launch(*args, **kwargs):
        assert kwargs == {"open_browser": False}
        events.append("launch")

    async def ticket(*args, **kwargs):
        return "private-original-ticket"

    monkeypatch.setattr(windows_consumer, "launch", launch)
    monkeypatch.setattr(browser_entry, "owner_browser_url", ticket)
    monkeypatch.setattr(deployment, "load_server_config", lambda *a, **k: {})
    monkeypatch.setattr(case.api, "Host", lambda _: host)
    monkeypatch.setattr(case, "healthy", lambda *a: {**health, "runtimeProjection": len(events)})
    monkeypatch.setattr(case.account, "certificate_marks", lambda _: ("owned", "certificate"))
    monkeypatch.setattr(case.account, "trust_targets", lambda _: (["owned-origin"], "leaf"))
    monkeypatch.setattr(case.account, "windows_root_has", lambda _: True)
    monkeypatch.setattr(case.account, "one_question", lambda asked, answer: asked == [answer])

    @contextmanager
    def answering(_steps, asked, *args):
        asked.append("yes")
        yield

    monkeypatch.setattr(case.account, "answering", answering)
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *a: True)
    monkeypatch.setattr(case, "reset_snapshot", lambda *a: deepcopy(next(snapshots)))
    monkeypatch.setattr(case, "reset_completed", lambda _host, identity: events.append(("completed", identity)))

    class Browser:
        def __init__(self, _host, client):
            self.origin, self.client = "https://localhost:8941", client
        def signin(self, value):
            assert value == "private-original-ticket"
            events.append("signin")
        def attach(self):
            events.append("attach")
            return {"hostInstanceId": health["instanceId"]}
        def action(self, name, args, identity):
            ledger = json.loads((exchange / "reset-ledger.json").read_text())
            assert any(item["id"] == identity and item["phase"] == "issued" for item in ledger["actions"].values())
            actions.append((name, deepcopy(args), identity))
            if args.get("apply") and fault == "lost-apply":
                raise TimeoutError("Original Apply response lost")
            return {"accepted": True, **({"sessionId": args["id"]} if name == "session.create" else {})}
        def detail_preview(self):
            consented = actions[-1][1]["sharedHome"]
            return {"allowed": consented, "sharedHome": consented, "requiresSharedHomeConsent": not consented,
                    "sharedScope": {"path": str(paths["shared"]) if fault != "foreign-shared" else "/foreign",
                                    "affectsOtherApps": True},
                    **({"operationId": "a" * 32, "confirmationToken": "b" * 32} if consented else {})}
        def request(self, method, path, *, headers=None, use_cookie=True):
            if path == "/api/state":
                return 401, [], b""
            if headers["X-Amplifier-Reset-Token"] == "0" * 32:
                return 404, [], b""
            assert use_cookie is False and headers["X-Amplifier-Client"] == self.client
            return 200, [("cache-control", "no-store")], json.dumps({"operationId": "a" * 32,
                "scope": "cleanStart", "phase": "unknown" if fault == "unknown-result" else "ready"}).encode()

    monkeypatch.setattr(case, "ResetBrowser", Browser)
    return SimpleNamespace(run=lambda: case.reset(stage, exchange, prepared, steps), actions=actions, events=events,
                           saved=saved, steps=steps, ledger=exchange / "reset-ledger.json", after=after,
                           before=before, previews=previews)


def test_reset_phase_requires_explicit_shared_consent_and_one_apply_preserving_unrelated_state(tmp_path, monkeypatch):
    trial = _reset_phase(monkeypatch, tmp_path)
    assert trial.run()["ok"] is True
    resets = [args for name, args, _ in trial.actions if name == "maintenance.reset"]
    assert [args["sharedHome"] for args in resets] == [False, True, True]
    assert sum(args.get("apply") is True for args in resets) == 1
    assert trial.events.count("signin") == trial.events.count("attach") == 1
    assert all(trial.steps.report["preservation"]["comparisons"].values())
    assert set(trial.steps.report["previewPreservation"]) == {"preview", "shared-preview"}
    assert all(all(proof["comparisons"].values())
               for proof in trial.steps.report["previewPreservation"].values())
    assert all(item["phase"] == "accepted" for item in json.loads(trial.ledger.read_text())["actions"].values())
    assert "b" * 32 not in json.dumps(trial.saved) + trial.ledger.read_text()
    assert "private-original-ticket" not in json.dumps(trial.saved) + trial.ledger.read_text()


@pytest.mark.parametrize("phase", [0, 1])
@pytest.mark.parametrize("scope", ["session", "settings", "task"])
def test_reset_preview_preservation_refusal_saves_hashes_before_failure_without_apply(
        tmp_path, monkeypatch, phase, scope):
    trial = _reset_phase(monkeypatch, tmp_path, preview_fault=(phase, scope))
    with pytest.raises(AssertionError, match="preview changed preserved state"):
        trial.run()
    name = ("preview", "shared-preview")[phase]
    proof = trial.saved[-1]["previewPreservation"][name]
    fields = {"session", "view", "settings", "shared", "paths", "dataIdentity",
              "server", "tls", "control", "sessionSecret", "task", "payload"}
    assert set(proof) == {"comparisons", "before", "after"}
    assert all(set(proof[part]) == fields for part in proof)
    assert proof["comparisons"] == {key: key != scope for key in fields}
    assert proof["before"][scope] == case.api.digest(trial.before[scope])
    assert proof["after"][scope] == case.api.digest(trial.previews[phase][scope])
    assert all(len(value) == 64 and set(value) <= set("0123456789abcdef")
               for part in ("before", "after") for value in proof[part].values())
    assert len(json.dumps(proof)) < 4096
    assert "private-changed-preview-value" not in json.dumps(trial.saved)
    assert "same-control" not in json.dumps(proof) and "same-secret" not in json.dumps(proof)
    assert "private-original-ticket" not in json.dumps(trial.saved)
    assert "b" * 32 not in json.dumps(trial.saved)
    resets = [args for action, args, _ in trial.actions if action == "maintenance.reset"]
    assert [args["sharedHome"] for args in resets] == [False, True][:phase + 1]
    assert not any(args.get("apply") for args in resets)
    assert len({identity for _, _, identity in trial.actions}) == len(trial.actions)
    assert trial.events.count("signin") == trial.events.count("attach") == 1
    assert "apply" not in trial.steps.report["actions"]
    assert "preservation" not in trial.steps.report


@pytest.mark.parametrize("fault", ["phase", "before-key", "after-key", "before-kind", "after-kind"])
def test_reset_preview_evidence_refuses_open_fields_without_recording_private_values(fault):
    fields = ("session", "view", "settings", "shared", "paths", "dataIdentity",
              "server", "tls", "control", "sessionSecret", "task", "payload")
    before = {key: "private-value" for key in fields}
    after, phase, saved = deepcopy(before), "preview", []
    if fault == "phase":
        phase = "private-unexpected-phase"
    elif fault == "before-key":
        before["private-unexpected-field"] = "private-value"
    elif fault == "after-key":
        after.pop("settings")
    elif fault == "before-kind":
        before = list(before)
    else:
        after = list(after)
    steps = SimpleNamespace(report={}, save=lambda: saved.append(True))
    with pytest.raises(AssertionError, match="evidence shape changed"):
        case.reset_preview_evidence(steps, phase, before, after)
    assert not steps.report and not saved


@pytest.mark.parametrize("fault,scope", [("held-input", "session"), ("tls", "tls"),
    ("unrelated-setting", "settings"), ("unrelated-shared", "shared")])
def test_reset_preservation_refusal_keeps_actual_after_evidence_before_assertion(tmp_path, monkeypatch, fault, scope):
    trial = _reset_phase(monkeypatch, tmp_path, fault=fault)
    with pytest.raises(AssertionError, match="protected data"):
        trial.run()
    proof = trial.saved[-1]["preservation"]
    assert proof["comparisons"][scope] is False
    assert proof["after"][scope] == case.api.digest(trial.after[scope])
    assert sum(args.get("apply") is True for _, args, _ in trial.actions) == 1


@pytest.mark.parametrize("fault,error,apply_count", [("foreign-shared", AssertionError, 0),
    ("unknown-result", AssertionError, 1), ("lost-apply", TimeoutError, 1)])
def test_reset_foreign_scope_or_uncertain_original_stops_without_another_apply(tmp_path, monkeypatch, fault, error, apply_count):
    trial = _reset_phase(monkeypatch, tmp_path, fault=fault)
    with pytest.raises(error):
        trial.run()
    assert sum(args.get("apply") is True for _, args, _ in trial.actions) == apply_count
    assert "preservation" not in trial.steps.report
    if fault == "lost-apply":
        assert trial.steps.report["actions"]["apply"]["phase"] == "issued"
        assert "b" * 32 not in trial.ledger.read_text()
