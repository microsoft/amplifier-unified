"""Consumer entry composition; real download/shortcut/trust is separate evidence."""
import asyncio
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from amplifier_web import windows_consumer as consumer


@pytest.fixture(autouse=True)
def one_at_a_time(monkeypatch):
    """Off Windows the installation lock has a stand-in; tests/test_windows_uninstall.py has its cases."""
    if os.name != "nt":
        from amplifier_web import windows_uninstall
        monkeypatch.setattr(windows_uninstall, "single", lambda root, **options: nullcontext())


def test_process_local_roots_preserve_accounts_and_user_git_policy(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    roots = []
    @contextmanager
    def directory(path, **kwargs):
        roots.append((path, kwargs))
        yield
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setenv("UV_TOOL_DIR", "other")
    monkeypatch.setenv("PYTHONPATH", "untrusted")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "owner-helper")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-never-persisted")
    before = dict(consumer.os.environ)
    result = consumer.environment(tmp_path, {"uv": str(tmp_path / "uv/uv.exe"),
                                            "git": str(tmp_path / "git/cmd/git.exe")})
    assert result["UV_TOOL_DIR"] == str(tmp_path / "tools")
    assert result["AMPLIFIER_HOME"] == str(tmp_path / "shared")
    assert result["AMPLIFIER_SESSION_STATE_HOME"] == str(tmp_path / "ownership")
    assert result["AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH"] == str(tmp_path / "capture")
    # This installation has the earlier store folder, so it keeps that one.
    assert result["AMPLIFIER_SOURCE_STORE"] == str(tmp_path / "source-store")
    assert "PYTHONPATH" not in result
    assert result["GIT_CONFIG_VALUE_0"] == "owner-helper"
    assert result["OPENAI_API_KEY"] == "synthetic-never-persisted"
    assert dict(consumer.os.environ) == before
    assert len(roots) == 13 and all(kwargs == {"owned_root": tmp_path, "create": False} for _, kwargs in roots)


def test_each_installation_resolves_the_source_store_folder_it_has(tmp_path, monkeypatch):
    """New setup makes "s"; an earlier installation keeps "source-store". Nothing is created or moved."""
    from amplifier_web import windows_files
    checked = []
    @contextmanager
    def directory(path, **kwargs):
        # The real owner opens the folder with its checks and never creates it here.
        assert kwargs == {"owned_root": path.parent, "create": False}
        checked.append(path.name)
        if not path.is_dir():
            raise FileNotFoundError(path)
        yield
    monkeypatch.setattr(windows_files, "directory", directory)
    tools = {"uv": "uv/uv.exe", "git": "git/cmd/git.exe"}
    folders = ("app", "shared", "ownership", "capture", "import", "tools", "tool-bin", "cache",
               "python", "python-bin", "temp")

    def installation(name, store):
        root = tmp_path / name
        for folder in (*folders, *store):
            (root / folder).mkdir(parents=True)
        return root

    assert (consumer.SOURCE_STORE, consumer.EARLIER_SOURCE_STORE) == ("s", "source-store")
    new = installation("new", ["s"])
    assert consumer.environment(new, tools)["AMPLIFIER_SOURCE_STORE"] == str(new / "s")
    assert checked[-2:] == ["source-store", "s"]
    earlier = installation("earlier", ["source-store"])
    assert consumer.environment(earlier, tools)["AMPLIFIER_SOURCE_STORE"] == str(earlier / "source-store")
    assert checked[-1] == "source-store"
    # Both folders: the one that an earlier launcher already uses stays in use.
    both = installation("both", ["s", "source-store"])
    assert consumer.source_store(both) == both / "source-store"
    # Neither folder: a damaged installation stops, as for every other private folder.
    damaged = installation("damaged", [])
    with pytest.raises(FileNotFoundError):
        consumer.environment(damaged, tools)
    # A store folder that exists and fails its checks is never replaced by the other name.
    refused = installation("refused", ["s", "source-store"])
    @contextmanager
    def unsafe(path, **kwargs):
        if path.name == "source-store":
            raise PermissionError("Windows private directory ACL differs")
        yield
    monkeypatch.setattr(windows_files, "directory", unsafe)
    with pytest.raises(PermissionError):
        consumer.source_store(refused)
    assert sorted(path.name for path in new.iterdir()) == sorted([*folders, "s"])
    assert sorted(path.name for path in earlier.iterdir()) == sorted([*folders, "source-store"])


def test_shortcut_and_first_task_put_the_installations_shell_first(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    @contextmanager
    def directory(path, **kwargs):
        yield
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(consumer.sys, "platform", "win32")
    monkeypatch.setattr(consumer.sys, "_base_executable", str(tmp_path / "python/python.exe"), raising=False)
    monkeypatch.setenv("PATH", "system32")
    value = {"uv": str(tmp_path / "uv/uv.exe"), "git": str(tmp_path / "git/cmd/git.exe")}
    # An installation whose private Git is still MinGit keeps its existing order.
    assert consumer.environment(tmp_path, value)["PATH"].split(consumer.os.pathsep)[0] == str(tmp_path / "uv")
    (tmp_path / "consumer-install.json").write_text("{}")
    (tmp_path / "git/bin").mkdir(parents=True)
    (tmp_path / "git/bin/bash.exe").write_bytes(b"MZ")
    entries = consumer.environment(tmp_path, value)["PATH"].split(consumer.os.pathsep)
    # System32's bash.exe only starts WSL; the agent's shell tool takes the first bash.
    assert entries[:3] == [str(tmp_path / "git/bin"), str(tmp_path / "uv"), str(tmp_path / "git/cmd")]
    assert entries[-1] == "system32"


def test_audit_reuses_native_archive_payload_reader_and_exact_graph(tmp_path, monkeypatch):
    from amplifier_web import app_component_graph as graph, app_release_artifacts, manual_app_handoff
    from amplifier_web import application_generations, app_updates, deployment, windows_files
    artifact = {"url": "https://github.com/microsoft/amplifier-unified/releases/download/v1.0.0/amplifier_unified-1.0.0-py3-none-any.whl",
                "path": str(tmp_path / "amplifier_unified-1.0.0-py3-none-any.whl"), "sha256": "a" * 64}
    value = {"artifact": artifact, "version": "1.0.0", "revision": "b" * 40,
             "graph": [{"name": "amplifier-unified", "version": "1.0.0",
                       "url": "https://github.com/microsoft/amplifier-unified", "revision": "b" * 40,
                       "delivery": {key: artifact[key] for key in ("url", "sha256")}}]}
    raw = [{"name": "amplifier-unified", "version": "1.0.0",
            "direct": {"url": Path(artifact["path"]).as_uri(), "archive_info": {}},
            "stamp": {"schema": 1, "repository": "microsoft/amplifier-unified",
                      "version": "1.0.0", "revision": "b" * 40}}]
    calls = []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, value))
    monkeypatch.setattr(app_release_artifacts, "verify", lambda *a: calls.append(("artifact", a)) or artifact)
    monkeypatch.setattr(manual_app_handoff, "_payload", lambda proof: calls.append(("payload", proof)))
    monkeypatch.setattr(consumer.subprocess, "run", lambda *a, **kw:
                        SimpleNamespace(returncode=0, stdout=json.dumps(raw)))
    binding = {"prefix": str(tmp_path / "tools/amplifier-unified"), "digest": "d" * 64}
    monkeypatch.setattr(application_generations, "bootstrap_identity", lambda prefix: binding)
    monkeypatch.setattr(app_updates, "installed_extras", lambda: [])
    saved = []
    monkeypatch.setattr(deployment, "write_private", lambda path, contents, **kw:
                        saved.append((path, json.loads(contents), kw)))
    assert consumer.audit(tmp_path) == {"ok": True, "version": "1.0.0", "revision": "b" * 40,
                                      "packageCount": 1, "modelRequests": 0}
    assert [row[0] for row in calls] == ["artifact", "payload"]
    assert calls[1][1]["binding"] == {"version": "1.0.0", "revision": "b" * 40}
    assert saved[0][0] == tmp_path / consumer.QUALIFICATION
    assert saved[0][2] == {"owned_root": tmp_path}
    proof = saved[0][1]
    assert proof["installation"] == binding
    assert proof["qualification"] == {"app": value["graph"][0], "artifact": artifact,
                                     "extras": [], "dependencyDigest": graph.digest([])}
    monkeypatch.setattr(windows_files, "address", Path)
    @contextmanager
    def directory(path, **kw):
        assert path == tmp_path and kw == {"owned_root": tmp_path}
        yield SimpleNamespace(read_private=lambda name, limit: json.dumps(proof).encode())
    monkeypatch.setattr(windows_files, "directory", directory)
    assert consumer.delivery_proof(tmp_path / "app") == proof
    for key, changed in (("receiptDigest", "0" * 64), ("schema", True)):
        old = proof[key]
        proof[key] = changed
        with pytest.raises(ValueError):
            consumer.delivery_proof(tmp_path / "app")
        proof[key] = old
    proof["qualification"]["dependencyDigest"] = "0" * 64
    with pytest.raises(ValueError, match="graph"):
        consumer.delivery_proof(tmp_path / "app")
    monkeypatch.setattr(consumer.subprocess, "run", lambda *a, **kw:
                        SimpleNamespace(returncode=0, stdout='[{"name":"other","version":"1"}]'))
    with pytest.raises(ValueError, match="graph"):
        consumer.audit(tmp_path)
    assert len(saved) == 1  # Failed graph cannot create new first-install proof.


def test_first_install_capture_uses_audited_proof_without_inventing_restart(tmp_path, monkeypatch):
    from amplifier_web import update_readiness as readiness, application_generations as generations
    monkeypatch.setattr(generations, "active", lambda home: None)
    monkeypatch.setattr(readiness.sys, "platform", "win32")
    manager = SimpleNamespace(home=tmp_path / "app", running_identity={},
                              service=SimpleNamespace(state={"updates": {}}))
    before = json.dumps(manager.service.state, sort_keys=True)
    proof = {"qualification": {"artifact": "test-only"}, "installation": {"digest": "a" * 64}}
    monkeypatch.setattr(consumer, "delivery_proof", lambda home: proof)
    calls = []
    monkeypatch.setattr(readiness, "_observed_artifact", lambda *args:
                        calls.append(args) or {"verified": True})
    assert readiness.capture_artifact(manager) == {"verified": True}
    assert calls == [(manager, proof["qualification"], proof["installation"])]
    assert json.dumps(manager.service.state, sort_keys=True) == before
    def missing(home):
        raise FileNotFoundError
    monkeypatch.setattr(consumer, "delivery_proof", missing)
    assert readiness.capture_artifact(manager) is None


@pytest.mark.parametrize("change", [None, "null", "missing", "empty", "prefix-type",
                                  "foreign-prefix", "digest-type", "digest-format",
                                  "changed-installation"])
def test_consumer_delivery_capture_composes_real_current_binding_checks(tmp_path, monkeypatch, change):
    import copy
    from amplifier_web import update_readiness as readiness, application_generations as generations
    from amplifier_web import app_component_graph as graph, app_release_artifacts as artifacts, windows_files
    root = tmp_path
    binding = {"prefix": str(root / "tools/amplifier-unified"), "digest": "d" * 64}
    artifact = {"url": "https://github.com/microsoft/amplifier-unified/releases/download/v1.0.0/amplifier_unified-1.0.0-py3-none-any.whl",
                "path": str(root / "amplifier_unified-1.0.0-py3-none-any.whl"), "sha256": "a" * 64}
    app = {"name": "amplifier-unified", "version": "1.0.0",
           "url": "https://github.com/microsoft/amplifier-unified", "revision": "b" * 40,
           "delivery": {key: artifact[key] for key in ("url", "sha256")}}
    receipt = {"graph": [app], "artifact": artifact}
    qualification = {"app": app, "artifact": artifact, "extras": [], "dependencyDigest": graph.digest([])}
    proof = {"schema": 1, "receiptDigest": consumer._receipt_digest(receipt),
             "installation": copy.deepcopy(binding), "qualification": qualification}
    if change == "null": proof["installation"] = None
    elif change == "missing": del proof["installation"]
    elif change == "empty": proof["installation"] = {}
    elif change == "prefix-type": proof["installation"]["prefix"] = 5
    elif change == "foreign-prefix": proof["installation"]["prefix"] = str(root / "foreign")
    elif change == "digest-type": proof["installation"]["digest"] = None
    elif change == "digest-format": proof["installation"]["digest"] = "not-a-digest"
    monkeypatch.setattr(consumer, "installation", lambda selected: (root, receipt))
    monkeypatch.setattr(windows_files, "address", Path)
    @contextmanager
    def directory(path, **kwargs):
        yield SimpleNamespace(read_private=lambda name, limit: json.dumps(proof).encode())
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(generations, "active", lambda home: None)
    observed_binding = {**binding, "digest": "e" * 64} if change == "changed-installation" else binding
    monkeypatch.setattr(generations, "bootstrap_identity", lambda prefix: observed_binding)
    # The actual normalized PEP610+source-stamp reader and _observed_artifact
    # execute, rather than replacing the very optional-binding check under test.
    raw = {"name": "amplifier-unified", "version": "1.0.0",
           "direct": {"url": Path(artifact["path"]).as_uri(), "archive_info": {}},
           "stamp": {"schema": 1, "repository": "microsoft/amplifier-unified",
                     "version": "1.0.0", "revision": "b" * 40}}
    monkeypatch.setattr(artifacts, "distribution_row", lambda dist: raw)
    dist = SimpleNamespace(locate_file=lambda name: Path(readiness.__file__).parent)
    monkeypatch.setattr(readiness.metadata, "distribution", lambda name: dist)
    monkeypatch.setattr(readiness.sys, "platform", "win32")
    manager = SimpleNamespace(home=root / "app", running_identity={"version": "1.0.0", "revision": "b" * 40},
                              service=SimpleNamespace(state={"updates": {}}))
    result = readiness.capture_artifact(manager)
    if change is None:
        assert result["installation"] == binding and result["app"] == app
    else:
        assert result is None
    assert manager.service.state == {"updates": {}}


@pytest.mark.parametrize("kind,entry", [
    ("windows-consumer-preview", "tools/amplifier-unified/Scripts/amplifier.exe"),
    ("windows-consumer-packaged", "bin/amplifier-unified.exe"),
])
def test_no_browser_launch_composes_existing_background_owner_without_reinstall(tmp_path, monkeypatch, kind, entry):
    from amplifier_web import windows_installation
    calls = []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {"kind": kind}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    async def prepare(root, launcher, env, *, identity, progress):
        assert callable(identity) and callable(env)
        assert progress == steps.append
        progress("ready")
        calls.append((root, launcher))
        return {"background": True, "created": False, "health": {"ok": True}}
    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    steps = []
    assert asyncio.run(consumer.launch(tmp_path, open_browser=False, progress=steps.append))["health"]["ok"]
    assert steps == ["ready"]
    assert calls == [(tmp_path, tmp_path / entry)]
    if kind == "windows-consumer-preview":
        import tomllib
        project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
        assert project["project"]["scripts"][Path(entry).stem] == "amplifier_web.cli:main"


def address_launch(tmp_path, monkeypatch, *, answer, kinds=("in-use",)):
    """Launch with a saved address that another owner holds; record every effect."""
    from amplifier_web import windows_installation
    events = []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    pending = list(kinds)
    async def prepare(root, launcher, env, *, identity, progress):
        if progress is not None:
            progress("address" if pending else "ready")
        events.append(("prepare", launcher))
        if pending:
            raise windows_installation.AddressUnavailable(pending.pop(0), 23456)
        return {"background": True, "created": False, "health": {"ok": True}}
    async def change(root, launcher, env):
        events.append(("change", launcher))
        return {"port": 31007, "previous": 23456}
    def notice(message, *, confirm=False):
        events.append(("notice", message, confirm))
        return answer
    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    monkeypatch.setattr(windows_installation, "change_address", change)
    monkeypatch.setattr(windows_installation, "owner_notice", notice)
    return events, tmp_path / "tools/amplifier-unified/Scripts/amplifier.exe"


@pytest.mark.parametrize("kind,phrase", [("in-use", "another program is using"),
                                        ("reserved", "Windows has reserved")])
def test_taken_saved_address_asks_before_moving_and_declining_changes_nothing(tmp_path, monkeypatch, kind, phrase):
    events, launcher = address_launch(tmp_path, monkeypatch, answer=False, kinds=(kind,))
    result = asyncio.run(consumer.launch(tmp_path))
    assert result == {"background": False, "address": {"available": False, "reason": kind}}
    assert [event[0] for event in events] == ["prepare", "notice"]  # No change, no second start.
    assert phrase in events[1][1] and events[1][2] is True


def test_confirmed_address_repair_selects_once_then_starts_the_same_installation(tmp_path, monkeypatch):
    from amplifier_web import windows_installation, deployment, browser_entry
    events, launcher = address_launch(tmp_path, monkeypatch, answer=True)
    # Browser entry after the repaired start is the ordinary path, covered below.
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["private-target"], "private-pin"))
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *a, **kw: False)
    steps = []
    result = asyncio.run(consumer.launch(tmp_path, progress=steps.append))
    assert result["health"]["ok"] and result["browser"]["opened"] is False
    assert steps == ["address", "ready"]
    assert [event[0] for event in events] == ["prepare", "notice", "change", "prepare"]
    assert events[2][1] == events[3][1] == launcher


def test_second_refusal_after_repair_is_reported_not_repaired_again(tmp_path, monkeypatch):
    events, _ = address_launch(tmp_path, monkeypatch, answer=True, kinds=("in-use", "reserved"))
    with pytest.raises(RuntimeError, match="adopted or stopped"):
        asyncio.run(consumer.launch(tmp_path))
    assert [event[0] for event in events] == ["prepare", "notice", "change", "prepare"]


def test_noninteractive_launch_gets_the_refusal_without_a_dialog_or_change(tmp_path, monkeypatch):
    events, _ = address_launch(tmp_path, monkeypatch, answer=True)
    with pytest.raises(RuntimeError, match="adopted or stopped"):
        asyncio.run(consumer.launch(tmp_path, open_browser=False))
    assert [event[0] for event in events] == ["prepare"]


def test_pending_certificate_review_does_not_issue_browser_grant(tmp_path, monkeypatch):
    from amplifier_web import windows_installation, deployment, browser_entry, updates
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    async def prepared(*args, identity, progress):
        return {"background": True, "created": False, "health": {"ok": True}}
    monkeypatch.setattr(windows_installation, "prepare_background", prepared)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["private-target"], "private-pin"))
    reviews = []
    monkeypatch.setattr(windows_installation, "review_browser_trust",
                        lambda *a, fresh: reviews.append(a) or False)
    async def forbidden(*args, **kwargs):
        pytest.fail("No browser command or transient grant before certificate decision")
    monkeypatch.setattr(updates, "process", forbidden)
    result = asyncio.run(consumer.launch(tmp_path))
    assert result["browser"] == {"opened": False, "reason": "certificate-review-pending"}
    assert result["health"]["ok"] and reviews == [(tmp_path, ["private-target"], "private-pin")]


def folder_state(monkeypatch, root, state):
    """What the start texts read about the installation folder: `whole`, `removing` or `deleted`.

    `whole`: setup completed it, and the app's folder is there. `removing`:
    an uninstall that deletes the folder wrote its journal. `deleted`: that
    uninstall finished; nothing of the installation is left.
    """
    from amplifier_web import windows_uninstall
    monkeypatch.setattr(windows_uninstall, "completed", lambda folder: folder == root and state != "deleted")
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda folder: folder == root and state == "removing")
    if state == "whole":
        (root / "app").mkdir(exist_ok=True)


def opening_launch(tmp_path, monkeypatch, outcome, *, listed=True, during=None, events=None, steps=(),
                   open_browser=True, progress=None, native=False, environment=None):
    """Launch with trust established, up to the one `open` command; record every effect.

    `during` is the state that the folder gets while the `open` command runs
    (the start step has ended then, and an uninstall can take the lock).
    `steps` are the names that the start step reports.
    """
    from amplifier_web import windows_installation, windows_consumer_shell, deployment, browser_entry, updates
    from amplifier_web import windows_consumer_desktop
    monkeypatch.setattr(windows_consumer_desktop, "launch", lambda root: native)
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", environment or (lambda *a: {"private": "environment"}))
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: listed)
    folder_state(monkeypatch, tmp_path, "whole")
    events = [] if events is None else events
    async def prepared(*args, identity, progress):
        for name in steps:
            progress(name)
        events.append(("prepared",)) if steps else None
        return {"background": True, "created": False, "health": {"ok": True}}
    monkeypatch.setattr(windows_installation, "prepare_background", prepared)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["private-target"], "private-pin"))
    monkeypatch.setattr(windows_installation, "review_browser_trust",
                        lambda *a, fresh: events.append(("trust",)) or True)
    async def process(*args, env, timeout):
        events.append(("command", args, env, timeout))
        if during:
            folder_state(monkeypatch, tmp_path, during)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    monkeypatch.setattr(updates, "process", process)
    monkeypatch.setattr(windows_installation, "owner_notice",
                        lambda message, **kw: events.append(("notice", message, kw)) or True)
    return asyncio.run(consumer.launch(tmp_path, open_browser=open_browser, progress=progress)), events


@pytest.mark.parametrize("native", [False, True], ids=["browser fallback", "native window"])
def test_reopen_prepares_payload_environment_only_when_a_launcher_child_uses_it(tmp_path, monkeypatch, native):
    from amplifier_web import browser_entry
    from amplifier_web.update_diagnostics import CommandOutput
    events = []
    monkeypatch.setenv("private", "before launch")  # Restore this process after the shortcut's own update.
    def environment(root, value):
        assert root == tmp_path
        events.append(("environment",))
        return {"private": "environment"}
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(browser_entry.OPENED),
                              native=native, events=events, environment=environment)
    if native:
        assert result["native"] == {"opened": True}
        assert events == [("trust",)]
        assert consumer.os.environ["private"] == "before launch"
    else:
        assert result["browser"] == {"opened": True}
        assert [event[0] for event in events] == ["trust", "environment", "command"]
        assert events[-1][2] == {"private": "environment"}


def recorded_start(monkeypatch, events, *, running=False):
    """Stand-ins for the lock of a running start and for its sign; both record when they begin and end."""
    from amplifier_web import windows_start

    @contextmanager
    def only(root):
        if running:
            raise windows_start.Running()
        events.append(("lock", root))
        try:
            yield
        finally:
            events.append(("unlock",))

    @contextmanager
    def sign():
        events.append(("sign",))
        try:
            yield SimpleNamespace(step=lambda name: events.append(("sign says", name)))
        finally:
            events.append(("sign gone",))
    monkeypatch.setattr(windows_start, "only", only)
    monkeypatch.setattr(windows_start, "sign", sign)


def test_a_start_shows_its_sign_from_its_first_step_until_the_browser_command_has_returned(tmp_path, monkeypatch):
    """The person sees that Amplifier is starting for the whole start, also after Yes to the certificate."""
    from amplifier_web import browser_entry
    from amplifier_web.update_diagnostics import CommandOutput
    events, reported = [], []
    recorded_start(monkeypatch, events)
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(browser_entry.OPENED), events=events,
                               steps=("address", "tls", "prepare", "task", "ready"), progress=reported.append)
    assert result["browser"] == {"opened": True}
    assert [event[0] for event in events] == [
        "lock", "sign",
        # The sign follows the start's own steps, so that it can say what a long step does.
        "sign says", "sign says", "sign says", "sign says", "sign says", "prepared",
        "trust", "command",  # The certificate question and the `open` command: the sign is still up.
        "sign gone", "unlock"]
    assert events[0] == ("lock", tmp_path)
    assert [event[1] for event in events if event[0] == "sign says"] == ["address", "tls", "prepare", "task", "ready"]
    assert reported == ["address", "tls", "prepare", "task", "ready"]  # The caller's own record, as before.


def test_the_sign_and_the_lock_end_before_the_message_that_sends_the_person_to_the_start_menu(tmp_path, monkeypatch):
    """The message says "open Amplifier from the Start menu". That click must start Amplifier."""
    from amplifier_web.update_diagnostics import CommandOutput
    events = []
    recorded_start(monkeypatch, events)
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(""), events=events)
    assert result["browser"] == {"opened": False, "reason": "not-confirmed"}
    assert [event[0] for event in events] == ["lock", "sign", "trust", "command", "sign gone", "unlock", "notice"]


def test_a_second_start_while_one_runs_opens_no_second_tab_and_shows_nothing(tmp_path, monkeypatch, capsys):
    """A second click on the Start-menu entry: no start step, no certificate step, no `open`, no message."""
    from amplifier_web import browser_entry, windows_installation
    from amplifier_web.update_diagnostics import CommandOutput
    events = []
    recorded_start(monkeypatch, events, running=True)
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(browser_entry.OPENED), events=events,
                               steps=("address",))
    assert result == {"browser": {"opened": False, "reason": "start-in-progress"}}
    assert events == []
    # The Start-menu entry's program ends with status 0 and shows nothing.
    monkeypatch.setattr(consumer.sys, "stdout", None)
    monkeypatch.setattr(windows_installation, "owner_notice",
                        lambda *args, **options: pytest.fail("A second start shows no message."))
    consumer.main(["--root", str(tmp_path)])
    assert events == [] and capsys.readouterr().out == ""


def test_a_start_that_opens_no_browser_takes_no_start_lock_and_shows_no_sign(tmp_path, monkeypatch):
    from amplifier_web.update_diagnostics import CommandOutput
    events, reported = [], []
    recorded_start(monkeypatch, events)
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(""), events=events, steps=("address",),
                               open_browser=False, progress=reported.append)
    assert result["health"]["ok"] and "browser" not in result
    assert events == [("prepared",)] and reported == ["address"]


def test_a_start_that_fails_takes_its_sign_and_its_lock_away_before_the_failure_message(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer_shell, windows_installation
    events = []
    recorded_start(monkeypatch, events)
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: True)
    folder_state(monkeypatch, tmp_path, "whole")

    async def failing(*args, identity, progress):
        progress("address")
        raise RuntimeError("The owned background host is not ready; private detail")
    monkeypatch.setattr(windows_installation, "prepare_background", failing)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda message, **kw: events.append(("notice", message)))
    monkeypatch.setattr(consumer.sys, "stdout", None)
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path)])
    assert stopped.value.code == 1
    assert [event[0] for event in events] == ["lock", "sign", "sign says", "sign gone", "unlock", "notice"]
    assert events[-1][1].startswith("Amplifier could not start.")


def _tracked_start(monkeypatch, events, state):
    """Install a real-mutex-style stand-in for windows_start.only and sign, recording events."""
    from amplifier_web import windows_start

    @contextmanager
    def only(root):
        if state["held"] or state.get("busy"):
            raise windows_start.Running()
        state["held"] += 1
        events.append("lock")
        try:
            yield
        finally:
            state["held"] -= 1
            events.append("unlock")

    @contextmanager
    def sign():
        events.append("sign")
        try:
            yield SimpleNamespace(step=lambda name: None)
        finally:
            events.append("sign gone")

    monkeypatch.setattr(windows_start, "only", only)
    monkeypatch.setattr(windows_start, "sign", sign)


def _stub_launch_base(tmp_path, monkeypatch, events):
    from amplifier_web import browser_entry, deployment, updates, windows_consumer_desktop
    from amplifier_web.update_diagnostics import CommandOutput

    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {"private": "env"})
    monkeypatch.setattr(windows_consumer_desktop, "launch", lambda root: False)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["private-target"], "private-pin"))
    folder_state(monkeypatch, tmp_path, "whole")

    async def open_command(*args, env, timeout):
        events.append("open")
        return CommandOutput(browser_entry.OPENED)

    monkeypatch.setattr(updates, "process", open_command)


def _run_second_launch(tmp_path):
    results = []
    thread = threading.Thread(target=lambda: results.append(asyncio.run(consumer.launch(tmp_path))))
    thread.start()
    thread.join(30)
    assert not thread.is_alive()
    return results


def test_taken_address_dialog_releases_locks_so_subsequent_start_menu_launch_succeeds(tmp_path, monkeypatch):
    """A buried AddressUnavailable dialog never holds windows_start.only or the installation lock."""
    from amplifier_web import windows_installation

    events, state = [], {"held": 0, "install": 0}
    _tracked_start(monkeypatch, events, state)
    _stub_launch_base(tmp_path, monkeypatch, events)
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *a, fresh: True)

    @contextmanager
    def one_at_a_time(root):
        assert state["install"] == 0, "installation lock must not be held across modal dialog"
        state["install"] += 1
        events.append("install-lock")
        try:
            yield
        finally:
            state["install"] -= 1
            events.append("install-unlock")

    monkeypatch.setattr(consumer, "_one_at_a_time", one_at_a_time)
    pending = ["in-use"]

    async def prepare(*args, identity, progress):
        events.append("prepare")
        if pending:
            raise windows_installation.AddressUnavailable(pending.pop(0), 23456)
        return {"background": True, "created": False, "health": {"ok": True}}

    second_results = []

    def notice(message, *, confirm=False):
        events.append("notice")
        assert state["held"] == 0, "windows_start.only must not be held while owner_notice is open"
        assert state["install"] == 0, "installation lock must not be held while owner_notice is open"
        second_results.extend(_run_second_launch(tmp_path))
        return False  # User later dismisses the buried first dialog.

    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    monkeypatch.setattr(windows_installation, "owner_notice", notice)

    first = asyncio.run(consumer.launch(tmp_path))
    assert first == {"background": False, "address": {"available": False, "reason": "in-use"}}
    assert second_results == [{"background": True, "created": False, "health": {"ok": True},
                               "browser": {"opened": True}}]
    assert state["held"] == 0 and state["install"] == 0
    assert events == [
        "lock", "sign", "install-lock", "prepare", "install-unlock", "sign gone", "unlock",
        "notice",
        "lock", "sign", "install-lock", "prepare", "install-unlock", "open", "sign gone", "unlock",
    ]


@pytest.mark.parametrize("during_dialog", ["none", "other-running", "already-started", "removing"])
def test_taken_address_confirmation_resumes_or_hands_off_cleanly(tmp_path, monkeypatch, during_dialog):
    """After Yes to AddressUnavailable, resume re-acquires locks or hands off cleanly to another launch/uninstall."""
    from amplifier_web import windows_installation

    events, state = [], {"held": 0, "busy": False}
    _tracked_start(monkeypatch, events, state)
    _stub_launch_base(tmp_path, monkeypatch, events)
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *a, fresh: True)
    pending = ["in-use"]

    async def prepare(*args, identity, progress):
        events.append("prepare")
        if pending:
            raise windows_installation.AddressUnavailable(pending.pop(0), 23456)
        return {"background": True, "created": False, "health": {"ok": True}}

    async def change(*args):
        events.append("change")
        if during_dialog == "already-started":
            raise windows_installation.HostAlreadyRunning("already running")
        return {"port": 31007, "previous": 23456}

    def notice(message, *, confirm=False):
        events.append("notice")
        if during_dialog == "other-running":
            state["busy"] = True
        elif during_dialog == "removing":
            folder_state(monkeypatch, tmp_path, "removing")
        return True

    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    monkeypatch.setattr(windows_installation, "change_address", change)
    monkeypatch.setattr(windows_installation, "owner_notice", notice)

    if during_dialog == "removing":
        with pytest.raises(consumer.Refused) as refused:
            asyncio.run(consumer.launch(tmp_path))
        assert refused.value.step == "removing"
        assert events == ["lock", "sign", "prepare", "sign gone", "unlock", "notice", "lock", "sign", "sign gone", "unlock"]
    elif during_dialog == "other-running":
        assert asyncio.run(consumer.launch(tmp_path)) == {"browser": {"opened": False, "reason": "start-in-progress"}}
        assert events == ["lock", "sign", "prepare", "sign gone", "unlock", "notice"]
    else:
        assert asyncio.run(consumer.launch(tmp_path))["browser"] == {"opened": True}
        assert events == [
            "lock", "sign", "prepare", "sign gone", "unlock",
            "notice",
            "lock", "sign", "change", "prepare", "open", "sign gone", "unlock",
        ]


@pytest.mark.parametrize("case", ["unreachable", "user-roots-disabled", "declined", "blocked", "post-add-unreachable"])
def test_trust_modal_dialogs_release_start_lock_so_a_second_launch_can_proceed(tmp_path, monkeypatch, case):
    """Any modal dialog during review_browser_trust releases windows_start.only and sign before showing."""
    from amplifier_web import windows_installation, windows_trust

    events, state, second_results = [], {"held": 0}, []
    _tracked_start(monkeypatch, events, state)
    _stub_launch_base(tmp_path, monkeypatch, events)

    async def prepared(*args, identity, progress):
        return {"background": True, "created": False, "health": {"ok": True}}

    monkeypatch.setattr(windows_installation, "prepare_background", prepared)
    monkeypatch.setattr(windows_trust, "candidate", lambda home, pin, fresh: b"saved-root")
    monkeypatch.setattr(windows_trust, "user_roots_disabled", lambda: case == "user-roots-disabled")
    monkeypatch.setattr(windows_trust, "contains", lambda der: False)
    monkeypatch.setattr(windows_trust, "replaced", lambda home, current: [])
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "71A44501 61589BA0 7236E01B 8BF48F15 5B4A7606")
    monkeypatch.setattr(windows_installation, "_export_certificate", lambda root: None)

    trust_answers = {
        "unreachable": ["unreachable", "trusted"],
        "user-roots-disabled": ["untrusted", "trusted"],
        "declined": ["untrusted", "trusted"],
        "blocked": ["untrusted", "trusted"],
        "post-add-unreachable": ["untrusted", "unreachable", "trusted"],
    }[case]
    terminal_notice_count = 1 if case in {"unreachable", "user-roots-disabled"} else 2

    def settled(urls, pin):
        return trust_answers.pop(0) if trust_answers else "trusted"

    def add_root(der):
        assert state["held"] == 0, "windows_start.only must not be held during Windows cert dialog"
        events.append("add_root")
        return {"declined": "declined", "blocked": "blocked", "post-add-unreachable": "added"}[case]

    def notice(message, **kw):
        assert state["held"] == 0, "windows_start.only must not be held while owner_notice is open"
        events.append("notice")
        if events.count("notice") == terminal_notice_count and not second_results:
            second_results.extend(_run_second_launch(tmp_path))
        return True

    monkeypatch.setattr(windows_installation, "settled_trust", settled)
    monkeypatch.setattr(windows_trust, "add_root", add_root)
    monkeypatch.setattr(windows_installation, "owner_notice", notice)

    first = asyncio.run(consumer.launch(tmp_path))
    assert first["browser"] == {"opened": False, "reason": "certificate-review-pending"}
    assert second_results == [{"background": True, "created": False, "health": {"ok": True},
                               "browser": {"opened": True}}]
    assert state["held"] == 0


@pytest.mark.parametrize("other_running", [False, True])
def test_trust_acceptance_reacquires_start_lock_for_recheck_and_open_or_yields(tmp_path, monkeypatch, other_running):
    """After accepting the cert dialog, lock/sign resume for post-add recheck and browser open (or yield cleanly)."""
    from amplifier_web import windows_installation, windows_trust

    events, state = [], {"held": 0, "busy": False}
    _tracked_start(monkeypatch, events, state)
    _stub_launch_base(tmp_path, monkeypatch, events)

    async def prepared(*args, identity, progress):
        return {"background": True, "created": False, "health": {"ok": True}}

    answers = ["untrusted", "trusted"]

    def settled(urls, pin):
        events.append(("settled", bool(state["held"])))
        return answers.pop(0)

    def notice(message, **kw):
        assert state["held"] == 0
        events.append("notice")
        return True

    def add_root(der):
        assert state["held"] == 0
        events.append("add_root")
        state["busy"] = other_running
        return "added"

    monkeypatch.setattr(windows_installation, "prepare_background", prepared)
    monkeypatch.setattr(windows_installation, "settled_trust", settled)
    monkeypatch.setattr(windows_installation, "owner_notice", notice)
    monkeypatch.setattr(windows_trust, "candidate", lambda home, pin, fresh: b"saved-root")
    monkeypatch.setattr(windows_trust, "user_roots_disabled", lambda: False)
    monkeypatch.setattr(windows_trust, "contains", lambda der: False)
    monkeypatch.setattr(windows_trust, "replaced", lambda home, current: [])
    monkeypatch.setattr(windows_trust, "thumbprint", lambda der: "71A44501 61589BA0 7236E01B 8BF48F15 5B4A7606")
    monkeypatch.setattr(windows_trust, "add_root", add_root)

    result = asyncio.run(consumer.launch(tmp_path))
    assert state["held"] == 0
    if other_running:
        assert result == {"browser": {"opened": False, "reason": "start-in-progress"}}
        assert events == ["lock", "sign", ("settled", True), "sign gone", "unlock", "notice", "add_root"]
    else:
        assert result["browser"] == {"opened": True}
        assert events == [
            "lock", "sign", ("settled", True),
            "sign gone", "unlock", "notice", "add_root",
            "lock", "sign", ("settled", True), "open",
            "sign gone", "unlock",
        ]


def test_first_start_reports_the_browser_on_the_open_commands_own_confirmation(tmp_path, monkeypatch):
    from amplifier_web import browser_entry
    from amplifier_web.update_diagnostics import CommandOutput
    result, events = opening_launch(tmp_path, monkeypatch, CommandOutput(
        "Amplifier is not ready yet.\n" + browser_entry.OPENED))
    assert result["browser"] == {"opened": True} and result["health"]["ok"]
    launcher = tmp_path / "tools/amplifier-unified/Scripts/amplifier.exe"
    # Trust first, then the one command; no message.
    assert events == [("trust",), ("command", (launcher, "--data-dir", tmp_path / "app", "--workspace",
                                               tmp_path / "workspace", "open"),
                                   {"private": "environment"}, 120)]
    # `open` waits for a restarting host and then needs about 10 seconds for
    # its last two requests. The launcher adds 50 seconds for the start of the
    # command (the generation check alone may take 30) and the browser call.
    assert events[1][3] == browser_entry.HOST_WAIT + 60 > browser_entry.HOST_WAIT + 10 + 30


def unconfirmed():
    from amplifier_web.update_diagnostics import CommandFailure, CommandOutput, CommandTimeout
    return [
        # Windows, after a generation took the command over: exit status 0 and
        # no confirmation. This was the silent first start of November 15.
        CommandOutput(""),
        CommandOutput("Browser opening disabled; no browser grant was issued."),
        CommandFailure({"returncode": 1}), CommandTimeout(120.0), OSError("launcher missing"),
    ]


@pytest.mark.parametrize("outcome", unconfirmed(), ids=lambda value: type(value).__name__)
def test_browser_that_did_not_open_gives_one_plain_message_and_no_second_attempt(tmp_path, monkeypatch, outcome):
    result, events = opening_launch(tmp_path, monkeypatch, outcome)
    assert result["browser"] == {"opened": False, "reason": "not-confirmed"} and result["health"]["ok"]
    assert [event[0] for event in events] == ["trust", "command", "notice"]  # One command, one message.
    message, options = events[2][1:]
    assert options == {}  # A statement, not a question.
    # Not "did not open" and not "is running": after its limit the launcher
    # knows neither. A command that a generation took over can still open the
    # browser, so the person looks for a tab first.
    assert message == ("Amplifier may not have opened in your browser.\n\n"
                       "Look for an Amplifier tab in your browser. If there is none, "
                       "open Amplifier from the Start menu: Amplifier. "
                       "If this message appears again, restart this PC.")


def test_browser_message_names_setup_when_the_start_menu_entry_does_not_exist(tmp_path, monkeypatch):
    # After an uninstall the folder can run without its Start-menu entry. The
    # next step must exist: the setup file adds the entry again.
    from amplifier_web.update_diagnostics import CommandOutput
    result, events = opening_launch(tmp_path, monkeypatch, CommandOutput(""), listed=False)
    assert result["browser"] == {"opened": False, "reason": "not-confirmed"}
    assert [event[0] for event in events] == ["trust", "command", "notice"]
    assert events[2][1] == ("Amplifier may not have opened in your browser.\n\n"
                            "Look for an Amplifier tab in your browser. If there is none, "
                            "run the Amplifier setup file again. It keeps your chats and settings.")


def test_browser_message_does_not_say_that_setup_keeps_chats_which_an_uninstall_deleted(tmp_path, monkeypatch):
    """An uninstall that deletes the folder can run while this start waits for the browser.

    The start then ends without a confirmation. When the folder is deleted,
    its message still names the setup file, which makes a new installation.
    It no longer says that the setup file keeps chats and settings.
    """
    from amplifier_web.update_diagnostics import CommandOutput
    result, events = opening_launch(tmp_path, monkeypatch, CommandOutput(""), listed=False, during="deleted")
    assert result["browser"] == {"opened": False, "reason": "not-confirmed"}
    assert events[2][1] == ("Amplifier may not have opened in your browser.\n\n"
                            "Look for an Amplifier tab in your browser. If there is none, "
                            "run the Amplifier setup file again.")


@pytest.mark.parametrize("listed", [False, True])
def test_browser_message_while_a_removal_runs_says_that_and_names_neither_setup_nor_a_new_start(
        tmp_path, monkeypatch, listed):
    """The uninstall wrote its journal while this start waited for the browser.

    From then on no start opens Amplifier, and setup installs nothing into
    this folder. So the message names neither: it is the text of a start on
    a folder whose removal began.
    """
    from amplifier_web.update_diagnostics import CommandOutput
    events = []
    recorded_start(monkeypatch, events)
    result, _ = opening_launch(tmp_path, monkeypatch, CommandOutput(""), listed=listed, during="removing",
                               events=events)
    assert result["browser"] == {"opened": False, "reason": "not-confirmed"}
    # One message, and it comes after the sign and the lock of this start have ended.
    assert [event[0] for event in events] == ["lock", "sign", "trust", "command", "sign gone", "unlock", "notice"]
    assert events[-1][1] == consumer._UNFINISHED["removing"]
    for wrong in ("setup file", "keeps your chats", "open Amplifier from the Start menu", "may not have opened"):
        assert wrong not in events[-1][1]


@pytest.mark.parametrize("missing", ["record", "journal", "app"])
def test_setup_keeps_chats_is_said_only_for_a_completed_folder_with_its_app_folder_and_no_removal(
        tmp_path, monkeypatch, missing):
    """Each of the three facts is needed for the sentence."""
    from amplifier_web import windows_uninstall
    folder_state(monkeypatch, tmp_path, "whole")
    assert consumer._setup_again(tmp_path) == "run the Amplifier setup file again. It keeps your chats and settings"
    if missing == "record":
        monkeypatch.setattr(windows_uninstall, "completed", lambda folder: False)
    elif missing == "journal":
        monkeypatch.setattr(windows_uninstall, "unfinished", lambda folder: True)
    else:
        (tmp_path / "app").rmdir()
    assert consumer._setup_again(tmp_path) == "run the Amplifier setup file again"


@pytest.mark.parametrize("first_setup", [True, False])
def test_first_setup_creates_the_identity_in_this_process_and_hands_windows_that_root(
        tmp_path, monkeypatch, first_setup):
    from amplifier_web import windows_installation, deployment, browser_entry, windows_tls
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    config = {"saved": "configuration"}
    monkeypatch.setattr(deployment, "load_server_config", lambda home: config)
    created = []
    fresh = b"root-created-in-this-process"
    monkeypatch.setattr(windows_tls, "create_identity", lambda home, value:
                        created.append((home, value)) or fresh)
    async def prepare(root, launcher, env, *, identity, progress):
        if first_setup:
            identity()
            # A repeated call finds the material and creates nothing; the first
            # in-memory root stays the one that Windows is asked about.
            monkeypatch.setattr(windows_tls, "create_identity", lambda home, value: None)
            identity()
        return {"background": True, "created": first_setup, "health": {"ok": True}}
    monkeypatch.setattr(windows_installation, "prepare_background", prepare)
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda *a: (["private-target"], "private-pin"))
    reviews = []
    monkeypatch.setattr(windows_installation, "review_browser_trust",
                        lambda *a, fresh: reviews.append((a, fresh)) or False)
    asyncio.run(consumer.launch(tmp_path))
    assert created == ([(tmp_path / "app", config)] if first_setup else [])
    # The exact in-memory root for a new identity; a later start reads the private store.
    assert reviews == [((tmp_path, ["private-target"], "private-pin"), fresh if first_setup else None)]
    assert reviews[0][1] is (fresh if first_setup else None)


def test_os_entries_require_audited_first_install_proof(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer_shell, windows_cli_path
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {"version": "1.0.0"}))
    monkeypatch.setattr(consumer, "delivery_proof", lambda home: None)
    calls = []
    path_calls = []
    monkeypatch.setattr(windows_cli_path, "ensure", lambda *a, **kw: path_calls.append((a, kw)))
    monkeypatch.setattr(windows_consumer_shell, "install", lambda *args: calls.append(args))
    with pytest.raises(ValueError, match="audit"):
        consumer.integrate(tmp_path)
    assert not calls and not path_calls
    monkeypatch.setattr(consumer, "delivery_proof", lambda home: {"audited": True})
    consumer.integrate(tmp_path)
    assert calls == [(tmp_path, "1.0.0")]
    assert path_calls == [((tmp_path / "app",), {"setup": True})]


def test_os_entries_are_added_under_the_installations_lock_and_refused_while_it_is_taken(tmp_path, monkeypatch):
    """An uninstall holds the lock while it removes the entries and deletes the installation's records."""
    from amplifier_web import windows_consumer_shell, windows_uninstall
    state = {"locked": False, "busy": False, "calls": []}

    @contextmanager
    def single(root, **options):
        assert root == tmp_path
        if state["busy"]:
            raise windows_uninstall.Busy()
        state["locked"] = True
        try:
            yield
        finally:
            state["locked"] = False
    monkeypatch.setattr(windows_uninstall, "single", single)

    def under_lock(name, result):
        def call(*args):
            assert state["locked"], name + " runs under the installation's lock"
            state["calls"].append(name)
            return result
        return call
    monkeypatch.setattr(consumer, "installation", under_lock("installation", (tmp_path, {"version": "1.0.0"})))
    monkeypatch.setattr(consumer, "delivery_proof", under_lock("proof", {"audited": True}))
    monkeypatch.setattr(windows_consumer_shell, "install", under_lock("install", {"shortcuts": 4}))
    assert consumer.integrate(tmp_path) == {"shortcuts": 4}
    assert state["calls"] == ["installation", "proof", "install"] and not state["locked"]
    # Another Amplifier window starts or removes this installation: nothing is read, nothing is added.
    state.update(busy=True, calls=[])
    with pytest.raises(consumer.Refused) as refused:
        consumer.integrate(tmp_path)
    assert refused.value.step == "busy" and state["calls"] == []
    # Setup reads the result of this command: a refusal is exit status 1 and one line.
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path), "--integrate"])
    assert stopped.value.code == 1 and state["calls"] == []


def test_windowless_failure_is_bounded_owner_notice_not_stderr_or_retry(tmp_path, monkeypatch):
    from amplifier_web import windows_installation
    def invalid(root):
        raise ValueError("synthetic-private-details-must-not-be-shown")
    monkeypatch.setattr(consumer, "audit", invalid)
    monkeypatch.setattr(consumer.sys, "stdout", None)
    notices = []
    monkeypatch.setattr(windows_installation, "owner_notice", notices.append)
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path), "--audit"])
    assert stopped.value.code == 1 and len(notices) == 1
    assert "synthetic-private" not in notices[0] and "No automatic retry" in notices[0]


@pytest.mark.parametrize("operation,confirmed", [("stop", True), ("uninstall", True), ("uninstall", False)])
def test_consumer_maintenance_uses_normal_owner_stop_and_preserves_files(tmp_path, monkeypatch, operation, confirmed):
    # An installation without Windows entries: only the normal owner stop runs.
    from amplifier_web import installation_health, windows_installation, windows_service
    events = []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, confirm:
                        events.append(("confirm", confirm)) or confirmed)
    async def working(home):
        return None
    monkeypatch.setattr(installation_health, "windows_working", working)
    monkeypatch.setattr(windows_service, "uninstall", lambda home, progress: events.append(("uninstall", home)))
    monkeypatch.setattr(windows_service, "command", lambda name, home: events.append((name, home)))
    retained = tmp_path / "user-data"
    retained.write_bytes(b"original")
    result = asyncio.run(consumer.maintenance(tmp_path, operation))
    assert events == [("confirm", True)] + ([(operation, tmp_path / "app")] if confirmed else [])
    assert retained.read_bytes() == b"original"
    assert result == ({"ok": True, "operation": operation, "userDataRetained": True,
                       "installationFilesRetained": True, **({"certificate": "none"} if operation == "uninstall" else {})}
                      if confirmed else {"ok": True, "cancelled": True})
    assert result.get("userDataRetained", result.get("cancelled")) is True

@pytest.mark.parametrize("operation,step,phrase", [
    ("stop", "stop-app", "could not stop its background app"),
    ("status", "status", "could not read its status"),
    ("uninstall", "task-read", "could not read its start-at-sign-in entry")])
def test_failed_maintenance_names_its_cause_and_next_step_not_the_old_generic_text(
        tmp_path, monkeypatch, operation, step, phrase):
    from amplifier_web import deployment, installation_health, windows_installation, windows_service
    notices, written = [], []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(consumer.sys, "stdout", None)
    monkeypatch.setattr(windows_installation, "owner_notice",
                        lambda text, confirm=False: notices.append((text, confirm)) or True)
    monkeypatch.setattr(deployment, "write_private", lambda path, raw, **kw: written.append((path, json.loads(raw))))
    def refuse(*args, **kwargs):
        if kwargs.get("progress"):
            kwargs["progress"]("task-read")
        raise windows_service.WindowsServiceError("synthetic-private-detail")
    async def status(home):
        refuse()
    async def working(home):
        return None
    monkeypatch.setattr(windows_service, "command", refuse)
    monkeypatch.setattr(windows_service, "uninstall", refuse)
    monkeypatch.setattr(installation_health, "status", status)
    monkeypatch.setattr(installation_health, "windows_working", working)
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path), "--" + operation])
    assert stopped.value.code == 1
    shown = [text for text, confirm in notices if not confirm]
    assert len(shown) == 1 and phrase in shown[0] and "restart this pc" in shown[0].lower()
    assert shown[0].endswith(f"Reference: {step}, WindowsServiceError")
    assert "synthetic-private-detail" not in shown[0] and "evidence" not in shown[0]
    # Stop and uninstall keep one private note of the failed step; a status read keeps none.
    if operation == "status":
        assert not written
    else:
        (path, record), = written
        assert path == tmp_path / "app/config/services" / consumer.RECORD
        assert (record["operation"], record["step"]) == (operation, step)


@pytest.mark.parametrize("operation,step", [("uninstall", "preparation"), ("stop", "stop-app"), ("status", "status")])
def test_maintenance_on_a_folder_that_fails_the_installation_check_writes_nothing(
        tmp_path, monkeypatch, capsys, operation, step):
    from amplifier_web import deployment
    def foreign(root):
        raise ValueError("Use this consumer installation's original shortcut.")
    monkeypatch.setattr(consumer, "installation", foreign)
    def unused(*args, **kwargs):
        raise AssertionError("No record may be written into an unchecked folder.")
    monkeypatch.setattr(deployment, "write_private", unused)
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path), "--" + operation])
    assert stopped.value.code == 1 and list(tmp_path.iterdir()) == []
    assert json.loads(capsys.readouterr().out) == {"ok": False, "step": step, "errorType": "ValueError"}
    if operation == "uninstall":
        assert "This uninstall stopped before it changed anything." in consumer.Unfinished(step, ValueError()).notice


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize("step", ["prepare", "ready", None])
@pytest.mark.parametrize("folder", ["whole", "deleted"])
def test_start_failure_message_matrix(tmp_path, monkeypatch, listed, step, folder):
    from amplifier_web import windows_consumer_shell
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: listed)
    folder_state(monkeypatch, tmp_path, folder)
    # After an uninstall that deleted the folder, the setup file makes a new
    # installation. It has no chats to keep, and the text does not say so.
    next_step = ("open Amplifier from the Start menu: Amplifier" if listed else
                 "run the Amplifier setup file again" + (
                     ". It keeps your chats and settings" if folder == "whole" else ""))
    if step == "prepare":
        expected = ("Amplifier could not prepare the remaining parts of the app. It downloads them from the internet.\n\n"
                    "Check that this PC is connected to the internet. Then " + next_step + "." +
                    (" You do not need to install it again." if listed else ""))
    else:
        expected = "Amplifier could not start.\n\nRestart Windows. Then " + next_step + "."
    assert consumer.start_failure(tmp_path, step) == expected
    if not listed:
        assert "Start menu" not in expected
    assert ("keeps your chats" in expected) == (folder == "whole" and not listed)


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize("step", ["prepare", "ready", None])
@pytest.mark.parametrize("error", [None, "entry"])
def test_a_start_that_fails_on_a_folder_whose_removal_began_says_that_and_not_the_setup_file(
        tmp_path, monkeypatch, listed, step, error):
    """With the journal of a removal in the folder there is one true text for a start.

    The launcher's own check of the installation can fail before the start
    looks for the journal: a removal deletes the launcher's records near its
    end. The earlier text then said "Restart Windows. Then run the Amplifier
    setup file again. It keeps your chats and settings." Neither step helps,
    and the chats are deleted.
    """
    from amplifier_web import windows_consumer_shell, windows_service
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: listed)
    folder_state(monkeypatch, tmp_path, "removing")
    problem = windows_service.TaskNotConfirmed(ENTRY) if error else None
    text = consumer.start_failure(tmp_path, step, problem)
    assert text == consumer._UNFINISHED["removing"]
    assert "does not open until it has finished" in text and "Uninstall Amplifier" in text
    for wrong in ("setup file", "keeps your chats", "Restart Windows", "internet", "Task Scheduler"):
        assert wrong not in text


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize("steps", [[], ["address", "tls", "prepare"], ["address", "task", "ready"]])
def test_a_shortcut_that_cannot_start_the_app_says_the_cause_and_the_next_step(
        tmp_path, monkeypatch, capsys, listed, steps):
    from amplifier_web import windows_installation, windows_consumer_shell
    shown = []

    async def failing(root, *, open_browser=True, progress):
        for step in steps:
            progress(step)
        raise RuntimeError("Runtime dependency preparation did not complete; private detail")
    monkeypatch.setattr(consumer, "launch", failing)
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: listed)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda message, **kw: shown.append(message))
    with pytest.raises(SystemExit):
        consumer.main(["--root", str(tmp_path)])
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and "private detail" not in json.dumps(result)
    assert result["message"] == consumer.start_failure(tmp_path, steps[-1] if steps else None)
    if not listed:
        assert "Start menu" not in result["message"]
    # Without a console (the shortcut uses pythonw) the same text is shown in a window.
    monkeypatch.setattr(consumer.sys, "stdout", None)
    with pytest.raises(SystemExit):
        consumer.main(["--root", str(tmp_path)])
    assert shown == [result["message"]]


def test_other_operations_keep_their_own_failure_text(tmp_path, monkeypatch, capsys):
    async def failing(root, operation):
        raise RuntimeError("stop failed")
    monkeypatch.setattr(consumer, "maintenance", failing)
    with pytest.raises(SystemExit):
        consumer.main(["--root", str(tmp_path), "--stop"])
    assert json.loads(capsys.readouterr().out) == {"ok": False, "errorType": "RuntimeError"}


ENTRY = "AmplifierUnified-S-1-5-21-100-200-300-1001"


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("cause", ["not-confirmed", "not-checked", "unreadable"])
def test_a_start_that_cannot_use_the_sign_in_entry_names_that_cause_and_not_the_internet(
        tmp_path, monkeypatch, capsys, cause, listed):
    # Measured after a computer rename: the entry existed, the earlier check
    # refused it, and the person was told to check the internet connection.
    from amplifier_web import windows_consumer_shell, windows_installation, windows_service
    shown = []
    problem = {"not-confirmed": windows_service.TaskNotConfirmed(ENTRY),
               "not-checked": windows_service.TaskNotConfirmed(ENTRY, retry=True),
               "unreadable": windows_service.WindowsServiceError("Task Scheduler refused; private detail")}[cause]

    async def failing(root, *, open_browser=True, progress):
        raise problem  # The start reads the task before it names any step.
    monkeypatch.setattr(consumer, "launch", failing)
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: listed)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda message, **kw: shown.append(message))
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path)])
    assert stopped.value.code == 1
    result = json.loads(capsys.readouterr().out)
    text = result["message"]
    assert result["errorType"] == type(problem).__name__ and text.startswith("Amplifier could not start")
    for wrong in ("internet", "first start", "private detail", "install it again", "changes only"):
        assert wrong not in text
    if cause == "not-confirmed":
        # The cause without a claim that someone changed the entry, the exact
        # entry, what deleting it does, and the case in which not to delete it.
        assert ("could not confirm that its start-at-sign-in entry in Windows belongs to this installation. "
                "It uses only an entry that it can confirm.\n\n") in text
        assert text.count(ENTRY) == 2 and "Task Scheduler Library" in text and "press the Delete key" in text
        assert "no longer starts when you sign in, until it makes a new entry" in text
        assert ("If you have another Amplifier installation for this Windows account, the entry can belong "
                "to it. Without the entry, that installation does not start when you sign in.\n\n"
                "If that is all right, delete the entry. ") in text
        assert ("4. Restart this PC.\n5. " + ("Open Amplifier from the Start menu: Amplifier."
                                               if listed else "Run the Amplifier setup file again.")
                + " It makes a new entry. Your chats and settings stay.") in text
        assert ("Start menu: Amplifier" in text) == listed
        assert "was changed" not in text and "tamper" not in text.lower()
    elif cause == "not-checked":
        # Windows gave no answer about the account. That can pass: nothing is deleted.
        assert "Windows could not check the account of Amplifier's start-at-sign-in entry" in text
        assert "2. Restart this PC.\n3. " + ("Open Amplifier from the Start menu: Amplifier." if listed
                                             else "Run the Amplifier setup file again.") in text
        assert "delete" not in text.lower() and ENTRY not in text
    else:
        # Any other failure keeps the text for a start that named no step.
        assert text == consumer.start_failure(tmp_path) and "Restart Windows" in text
        assert "delete" not in text.lower() and ENTRY not in text
    # Without a console (the shortcut uses pythonw) the same text is shown in a window.
    monkeypatch.setattr(consumer.sys, "stdout", None)
    with pytest.raises(SystemExit):
        consumer.main(["--root", str(tmp_path)])
    assert shown == [text]


@pytest.mark.parametrize("purpose", ["start", "status", "uninstall", "removal"])
def test_an_entry_that_was_not_confirmed_does_not_send_the_person_to_another_installation(purpose):
    """The four texts that give the steps to delete the entry, each complete after its opening.

    The earlier sentence was "Then do not delete the entry: use that
    installation, or uninstall it first." An entry of another installation
    can have the same cause (the Windows account was renamed, and both
    installations are this account's). Then that installation does not
    start and does not uninstall either, and deleting the entry is its
    repair too. The sentence now says what that installation does not have
    without the entry. It does not say that the installation starts today,
    and it does not tell the person to keep the entry. That holds for a
    start, a status, an uninstall and a removal that goes on.
    """
    opening, _, rest = consumer.entry_notice(purpose, ENTRY, False).partition("\n\n")
    assert opening and "entry" not in opening
    removes = purpose in ("uninstall", "removal")
    assert rest == (
        "Amplifier could not confirm that its start-at-sign-in entry in Windows belongs to this installation. "
        "It uses only an entry that it can confirm.\n\n"
        f"The entry is the task named {ENTRY} in Windows Task Scheduler. If you have another Amplifier "
        "installation for this Windows account, the entry can belong to it. Without the entry, that "
        "installation does not start when you sign in.\n\n"
        "If that is all right, delete the entry. Amplifier then no longer starts when you sign in"
        + (".\n" if removes else ", until it makes a new entry in step 5.\n") +
        "1. Open the Start menu, type Task Scheduler and open it.\n"
        "2. Select Task Scheduler Library.\n"
        f"3. Select the task named {ENTRY}, press the Delete key and confirm.\n"
        "4. Restart this PC.\n"
        "5. " + ("Uninstall Amplifier again." if removes else
                 "Open Amplifier from the Start menu: Amplifier. It makes a new entry. "
                 "Your chats and settings stay."))
    for wrong in ("use that installation", "uninstall it first", "do not delete", "no longer starts when you sign in. If"):
        assert wrong not in rest
    # A stop needs no confirmed entry, and Windows gave no answer in the other case: neither deletes.
    for text in (consumer.entry_notice("stop", ENTRY, False), consumer.entry_notice(purpose, ENTRY, True)):
        assert "delete" not in text.lower() and "another Amplifier installation" not in text


def test_a_renamed_windows_account_gets_the_steps_that_make_a_new_entry(tmp_path, monkeypatch):
    """A stated limit (follow-up B6): Amplifier does not repair this by itself.

    Task Scheduler keeps the account's earlier name in the sign-in trigger.
    After a rename that name maps to nothing, and the computer's name still
    maps. The ownership check refuses that, as it refuses the name of a
    deleted other account: it cannot tell the two apart. The person gets the
    steps to delete the entry; the next start then makes a new one.
    """
    from test_windows_service import AUTHORITY, SID, _trigger_xml, _windows_names
    from amplifier_web import windows_consumer_shell, windows_service
    _windows_names(monkeypatch, {"PC\\Former": None, "PC": (AUTHORITY, 3)})
    with pytest.raises(windows_service.TaskNotConfirmed) as refused:
        windows_service.owned_spec(_trigger_xml("PC\\Former"), SID)
    assert refused.value.retry is False and refused.value.entry == "AmplifierUnified-" + SID
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: True)
    folder_state(monkeypatch, tmp_path, "whole")
    text = consumer.start_failure(tmp_path, None, refused.value)
    assert text == consumer.entry_notice("start", "AmplifierUnified-" + SID, False)
    assert text.startswith("Amplifier could not start.\n\nAmplifier could not confirm that its start-at-sign-in entry")
    assert text.endswith("4. Restart this PC.\n5. Open Amplifier from the Start menu: Amplifier. "
                         "It makes a new entry. Your chats and settings stay.")


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("operation,step,opening", [
    ("uninstall", "task-read", "This uninstall stopped before it changed anything."),
    ("stop", "stop-app", "Amplifier did not stop its background app.")])
def test_stop_and_uninstall_name_an_entry_that_was_not_confirmed_and_a_next_step_that_fits(
        tmp_path, monkeypatch, operation, step, opening, retry):
    from amplifier_web import deployment, installation_health, windows_installation, windows_service
    notices, written = [], []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(consumer.sys, "stdout", None)
    monkeypatch.setattr(windows_installation, "owner_notice",
                        lambda text, confirm=False: notices.append((text, confirm)) or True)
    monkeypatch.setattr(deployment, "write_private", lambda path, raw, **kw: written.append(json.loads(raw)))

    def refuse(*args, **kwargs):
        if kwargs.get("progress"):
            kwargs["progress"]("task-read")
        raise windows_service.TaskNotConfirmed(ENTRY, retry=retry)

    async def working(home):
        return None
    monkeypatch.setattr(windows_service, "command", refuse)
    monkeypatch.setattr(windows_service, "uninstall", refuse)
    monkeypatch.setattr(installation_health, "windows_working", working)
    with pytest.raises(SystemExit) as stopped:
        consumer.main(["--root", str(tmp_path), "--" + operation])
    assert stopped.value.code == 1
    (text,) = [text for text, confirm in notices if not confirm]
    assert text.startswith(opening + "\n\n") and text.endswith(f"Reference: {step}, TaskNotConfirmed")
    # The earlier texts for these steps name a wrong cause or a wrong next step.
    # No claim about changes either: a start can make an entry and then not confirm it.
    for wrong in ("You can keep using it", "could not read its start-at-sign-in entry",
                  "could not stop its background app", "Wait a few minutes", "changes only"):
        assert wrong not in text
    if operation == "stop":
        # One next step for both causes: the way to stop the app now.
        assert ("Windows could not check the account" if retry else
                "could not confirm that its start-at-sign-in entry") in text
        assert text.endswith("To stop the app now, sign out of Windows or restart this PC.\n\n"
                             "Reference: stop-app, TaskNotConfirmed")
        assert "delete" not in text.lower() and "1. " not in text
    elif retry:
        assert "Windows could not check the account" in text and "2. Restart this PC." in text
        assert "delete" not in text.lower() and "3. Uninstall Amplifier again." in text
    elif operation == "uninstall":
        assert "could not confirm that its start-at-sign-in entry" in text and text.count(ENTRY) == 2
        assert "Amplifier then no longer starts when you sign in.\n1. " in text
        assert "4. Restart this PC.\n5. Uninstall Amplifier again.\n\nReference" in text
        assert "makes a new entry" not in text
    (record,) = written
    assert (record["operation"], record["step"], record["errorType"]) == (operation, step, "TaskNotConfirmed")


@pytest.mark.parametrize("entry", [None, {"name": ENTRY, "retry": False}, {"name": ENTRY, "retry": True}])
def test_status_window_names_an_entry_that_was_not_confirmed(tmp_path, monkeypatch, entry):
    from amplifier_web import installation_health, windows_installation
    shown = []
    result = {"ok": False, "service": "unavailable", "message": "Health text.", "nextStep": "Health step.",
              **({"entry": entry} if entry else {})}

    async def status(home):
        return result
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(consumer.sys, "stdout", None)
    monkeypatch.setattr(installation_health, "status", status)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, **kw: shown.append(text) or True)
    assert asyncio.run(consumer.maintenance(tmp_path, "status")) == result
    (text,) = shown
    if entry is None:
        assert text == "Health text."
    else:
        assert text == consumer.entry_notice("status", ENTRY, entry["retry"])
        assert text.startswith("Amplifier could not read its status.\n\n")
        assert ("delete" not in text.lower()) == entry["retry"]


@pytest.mark.parametrize("kind", ["called_process", "timeout"])
def test_main_surfaces_desktop_launch_subprocess_errors(tmp_path, monkeypatch, capsys, kind):
    import subprocess
    from amplifier_web import windows_consumer_shell, windows_installation, windows_uninstall
    error = (subprocess.CalledProcessError(1, ["Amplifier.exe", "--register-installation", "AmplifierUnified-test"])
             if kind == "called_process" else
             subprocess.TimeoutExpired(["Amplifier.exe", "--register-installation", "AmplifierUnified-test"], 65))
    shown = []

    async def failing_launch(root, *, open_browser=True, progress=None):
        error._amplifier_start_step = "desktop"
        raise error

    monkeypatch.setattr(consumer, "launch", failing_launch)
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda root: False)
    monkeypatch.setattr(windows_consumer_shell, "listed", lambda root: True)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, **kw: shown.append(text) or True)

    # With stdout attached: emits structured JSON and exits 1.
    with pytest.raises(SystemExit) as exited:
        consumer.main(["--root", str(tmp_path)])
    assert exited.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errorType"] == type(error).__name__
    assert "background service is running" in payload["message"]
    assert "desktop window did not open" in payload["message"]
    assert "open Amplifier from the Start menu: Amplifier" in payload["message"]
    assert shown == []

    # Under pythonw (stdout is None): shows owner_notice instead of silent crash.
    monkeypatch.setattr(consumer.sys, "stdout", None)
    with pytest.raises(SystemExit) as exited_gui:
        consumer.main(["--root", str(tmp_path)])
    assert exited_gui.value.code == 1
    assert len(shown) == 1
    assert "background service is running" in shown[0]
    assert "taskbar notification area" in shown[0]


@pytest.mark.parametrize("kind", ["called_process", "timeout"])
def test_start_classifies_desktop_subprocess_errors_without_progress_or_browser_fallback(tmp_path, monkeypatch, kind):
    import subprocess
    from contextlib import nullcontext
    from amplifier_web import browser_entry, deployment, windows_consumer_desktop as desktop, windows_installation, windows_uninstall
    error = (subprocess.CalledProcessError(1, ["Amplifier.exe", "--register-installation", "AmplifierUnified-test"])
             if kind == "called_process" else
             subprocess.TimeoutExpired(["Amplifier.exe", "--register-installation", "AmplifierUnified-test"], 65))
    root = tmp_path / "Amplifier"
    (root / "app").mkdir(parents=True)
    steps = []
    browser_called = []

    monkeypatch.setattr(consumer, "_one_at_a_time", lambda r: nullcontext())
    monkeypatch.setattr(consumer, "environment", lambda r, v: {})
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda r: False)

    async def fake_prepare(r, launcher, env, *, identity, progress=None):
        if progress is not None:
            progress("ready")
        return {"background": True}

    monkeypatch.setattr(windows_installation, "prepare_background", fake_prepare)
    monkeypatch.setattr(windows_installation, "review_browser_trust", lambda *a, **kw: True)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {})
    monkeypatch.setattr(browser_entry, "_owner_probe_targets", lambda home, cfg: (["https://127.0.0.1:29551"], b"pin"))
    monkeypatch.setattr(desktop, "launch", lambda r: (_ for _ in ()).throw(error))

    async def fake_browser(*a, **kw):
        browser_called.append(True)
        return True

    monkeypatch.setattr(consumer, "browser_opened", fake_browser)

    with pytest.raises(type(error)) as caught:
        asyncio.run(consumer._start(root, {}, True, steps.append))
    assert caught.value is error
    assert getattr(caught.value, "_amplifier_start_step", None) == "desktop"
    assert steps == ["ready"]
    assert browser_called == []


def test_maintenance_skips_full_file_verification_for_status_stop_and_uninstall(tmp_path, monkeypatch):
    from amplifier_web import installation_health, windows_installation, windows_uninstall
    seen = []

    def fake_env(root, value, **kw):
        seen.append(kw)
        return {}

    async def fake_status(home):
        return {"ok": True, "message": "Ready."}

    async def fake_uninstall(root):
        return {"ok": True, "cancelled": True}

    async def fake_prepare(r, launcher, env, *, identity, progress=None):
        env()
        return {"background": True}

    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", fake_env)
    monkeypatch.setattr(consumer, "_uninstall", fake_uninstall)
    monkeypatch.setattr(consumer, "_one_at_a_time", lambda root: nullcontext())
    monkeypatch.setattr(windows_uninstall, "unfinished", lambda root: False)
    monkeypatch.setattr(installation_health, "status", fake_status)
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, confirm=False: False)
    monkeypatch.setattr(windows_installation, "prepare_background", fake_prepare)

    for operation in ("status", "stop", "uninstall"):
        seen.clear()
        assert asyncio.run(consumer.maintenance(tmp_path, operation))["ok"] is True
        assert seen == [{"verify_files": False}], f"{operation} should skip full file hashing"

    # Launch still retains default full file verification (verify_files=True).
    seen.clear()
    assert asyncio.run(consumer._start(tmp_path, {}, False, None)) == {"background": True}
    assert seen == [{}]


def test_stop_maintenance_closes_headless_tray_after_confirmed_service_stop(tmp_path, monkeypatch):
    from amplifier_web import windows_consumer_desktop as desktop, windows_installation, windows_service
    events = []
    monkeypatch.setattr(consumer, "installation", lambda root: (root, {}))
    monkeypatch.setattr(consumer, "environment", lambda *a, **kw: {})
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, confirm=False: True)
    monkeypatch.setattr(windows_service, "command", lambda name, home: events.append(("service", name, home)))
    monkeypatch.setattr(desktop, "close_tray", lambda root: events.append(("tray", root)) or [42])

    result = asyncio.run(consumer.maintenance(tmp_path, "stop"))
    assert result == {"ok": True, "operation": "stop", "userDataRetained": True, "installationFilesRetained": True}
    assert events == [("service", "stop", tmp_path / "app"), ("tray", tmp_path)]

    # Best-effort tray close failure must not turn a confirmed service stop into an error.
    events.clear()
    def fail_tray(root):
        events.append(("tray-fail", root))
        raise OSError("desktop unavailable")
    monkeypatch.setattr(desktop, "close_tray", fail_tray)
    result = asyncio.run(consumer.maintenance(tmp_path, "stop"))
    assert result["ok"] is True
    assert events == [("service", "stop", tmp_path / "app"), ("tray-fail", tmp_path)]

    # When service stop fails, tray is NOT closed.
    events.clear()
    def fail_service(name, home):
        events.append(("service-fail", name))
        raise windows_service.WindowsServiceError("stop failed")
    monkeypatch.setattr(windows_service, "command", fail_service)
    monkeypatch.setattr(desktop, "close_tray", lambda root: events.append(("tray", root)))
    with pytest.raises(consumer.Unfinished):
        asyncio.run(consumer.maintenance(tmp_path, "stop"))
    assert events == [("service-fail", "stop")]

    # When user cancels the Stop confirmation, neither service stop nor tray close runs.
    events.clear()
    monkeypatch.setattr(windows_installation, "owner_notice", lambda text, confirm=False: False)
    assert asyncio.run(consumer.maintenance(tmp_path, "stop")) == {"ok": True, "cancelled": True}
    assert events == []



