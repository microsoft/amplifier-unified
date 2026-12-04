"""Admission, provenance and no-replay contracts of actual hosted Inno tests."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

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


def test_failure_retains_location_without_arbitrary_private_message():
    try:
        raise ValueError("private secret and provider response")
    except ValueError as error:
        value = case.failure(error)
    assert value["errorType"] == "ValueError"
    assert value["frames"][-1]["function"] == "test_failure_retains_location_without_arbitrary_private_message"
    assert "secret" not in json.dumps(value) and "provider response" not in json.dumps(value)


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
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && inputs.online_installer && !inputs.stop_during_preparation && !inputs.foreground_only }}"
    assert job["runs-on"] == "${{ inputs.target == 'windows-aarch64' && 'windows-11-arm' || 'windows-2025' }}"
    assert job["env"][case.account.OPT_IN] == "1"
    keys = [(index, step) for index, step in enumerate(job["steps"])
            if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(keys) == 1
    index, step = keys[0]
    assert step["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run"
    cleanup, upload = job["steps"][index + 1:]
    assert cleanup["if"] == upload["if"] == "always()"
    assert not cleanup.get("env") and not upload.get("env")
    assert upload["with"]["path"] == "${{ runner.temp }}/standard-account-evidence/"
    assert all("continue-on-error" not in step for step in job["steps"])
