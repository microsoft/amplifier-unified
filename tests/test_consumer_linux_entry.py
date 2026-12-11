"""Ordinary Linux setup entry keeps user paths, trust and existing choices."""
from pathlib import Path
import json
import runpy
import shlex
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_browser_setup as browser

ROOT = Path(__file__).parents[1]
setup = runpy.run_path(str(ROOT / "packaging/consumer/linux/setup.py"))


def test_bare_installer_entry_needs_no_application_import(tmp_path):
    """The outer Python has no app packages; only the verified Python does."""
    entry = tmp_path / "setup.py"
    entry.write_bytes((ROOT / "packaging/consumer/linux/setup.py").read_bytes())
    result = subprocess.run([sys.executable, "-I", "-S", "-B", str(entry), "--help"],
                            capture_output=True, text=True, cwd=tmp_path, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "Install the included Amplifier" in result.stdout


@pytest.mark.parametrize("stopped,edited", [(False, False), (True, False), (False, True)])
def test_verified_package_finishes_https_setup_in_real_isolated_child(tmp_path, monkeypatch, stopped, edited):
    from amplifier_web.consumer_network import prepare_consumer_network
    root = tmp_path / "installed"
    home = root / "app"
    home.mkdir(parents=True)
    result = {"schemaVersion": 1, "ok": True, "status": "installed" if stopped else "ready",
              "root": str(root), "home": str(home), "launcher": str(root / "bin/amplifier"),
              "operation": {"id": "a" * 32, "root": str(root)},
              "service": {"ready": not stopped, "requested": not stopped},
              "network": prepare_consumer_network(home)}
    if edited:
        browser.browser_guidance(result)
        (root / "browser-setup/index.html").write_text("The person's own guidance")
    before = {path: path.read_bytes() for path in (home / "config").rglob("*") if path.is_file()}
    # The installed candidate supplies this package via site-packages. Select
    # the source package only for this isolated child, without copying modules
    # or modifying the shared test interpreter.
    original_run = subprocess.run
    calls = []
    def child(command, **options):
        calls.append(command)
        assert command[:5] == [sys.executable, "-B", "-I", "-m", "amplifier_web.consumer_browser_setup"]
        return original_run([sys.executable, "-B", "-I", "-c",
            "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
            "runpy.run_module('amplifier_web.consumer_browser_setup',run_name='__main__')",
            str(ROOT), *command[5:]], **options)
    monkeypatch.setattr(subprocess, "run", child)
    monkeypatch.setenv("DISPLAY", ":8")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "desktop"))
    args = SimpleNamespace(headless=True, no_open=True, foreground=False, no_start=stopped)
    finished = setup["finish_setup"](sys.executable, result, args)
    assert len(calls) == 1 and "--headless" in calls[0] and "--no-open" in calls[0]
    for key in ("root", "home", "launcher", "operation", "status", "service", "network"):
        assert finished[key] == result[key]
    assert before == {path: path.read_bytes() for path in (home / "config").rglob("*") if path.is_file()}
    assert not (tmp_path / "desktop").exists() and "browserLaunchRequested" not in finished
    if edited:
        assert not finished["ok"] and finished["completion"]["status"] == "failed"
        assert "installed" in finished["message"] and "guide differs" in finished["message"]
        assert (root / "browser-setup/index.html").read_text() == "The person's own guidance"
    else:
        assert finished["ok"]
        assert Path(finished["browserSetup"]["guide"]).is_file()
        assert finished["browserTrustVerified"] is False
        assert ("Start Amplifier:" if stopped else "Open Amplifier:") in finished["message"]


@pytest.mark.parametrize("outcome", ["timeout", "malformed", "empty", "failed-exit"])
def test_unknown_completion_preserves_completed_setup_without_replay(tmp_path, monkeypatch, outcome):
    result = {"schemaVersion": 1, "ok": True, "status": "ready", "root": str(tmp_path),
              "operation": {"id": "a" * 32, "root": str(tmp_path)}, "service": {"ready": True}}
    calls = []
    def child(command, **options):
        calls.append(command)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 90)
        return SimpleNamespace(returncode=1 if outcome == "failed-exit" else 0,
            stdout={"empty": "", "malformed": "not a result", "failed-exit": json.dumps(result)}[outcome])
    monkeypatch.setattr(subprocess, "run", child)
    args = SimpleNamespace(headless=True, no_open=True, foreground=False, no_start=False)
    finished = setup["finish_setup"]("verified-python", result, args)
    assert len(calls) == 1
    assert finished == {**result, "ok": False, "completion": {"status": "unknown"}, "message": finished["message"]}
    assert "installed" in finished["message"]


@pytest.mark.parametrize("entry", ["online", "offline"])
@pytest.mark.parametrize("existing", [None, "amplifier", "amplifier-unified", "amplifier-host"])
def test_linux_default_uses_product_name_and_finds_either_retained_root(tmp_path, monkeypatch, entry, existing):
    from amplifier_web import consumer_online
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(consumer_online.sys, "platform", "linux")
    base = tmp_path / ".local/share"
    if existing:
        root = base / existing
        root.mkdir(parents=True)
        (root / "recovery-evidence").write_bytes(b"owned by discovery, not the default selector")
    choose = consumer_online.default_destination if entry == "online" else setup["default_destination"]
    assert choose() == base / (existing or "amplifier")
    if existing is None:
        assert not base.exists()
    else:
        assert (root / "recovery-evidence").is_file()


@pytest.mark.parametrize("entry", ["online", "offline"])
@pytest.mark.parametrize("names", [("amplifier", "amplifier-unified"), ("amplifier", "amplifier-host"),
                                   ("amplifier-unified", "amplifier-host")])
def test_linux_default_refuses_multiple_folders_without_choosing_or_mutating(tmp_path, monkeypatch, entry, names):
    from amplifier_web import consumer_online
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(consumer_online.sys, "platform", "linux")
    roots = [tmp_path / ".local/share" / name for name in names]
    for root in roots:
        root.mkdir(parents=True)
        (root / "kept").write_bytes(b"retained")
    choose = consumer_online.default_destination if entry == "online" else setup["default_destination"]
    with pytest.raises(ValueError, match="explicitly"):
        choose()
    assert all((root / "kept").read_bytes() == b"retained" for root in roots)


def test_desktop_shortcut_uses_desktop_quoting_and_preserves_user_edits(tmp_path):
    launcher = tmp_path / 'space % "dollar$`backslash\\' / "amplifier-unified"
    destination = tmp_path / "apps/amplifier.desktop"
    browser.desktop_entry(launcher, destination)
    text = destination.read_text()
    assert '%%' in text and '\\"' in text and '\\$' in text and '\\`' in text
    assert ' open\n' not in text and 'Terminal=false' in text
    icon = destination.with_suffix('.png')
    assert f'Icon={icon}\n' in text
    assert icon.read_bytes() == (ROOT / 'amplifier_web/static/branding/icons/amplifier-icon-128.png').read_bytes()
    browser.desktop_entry(launcher, destination)
    destination.write_text("User selected a different command")
    with pytest.raises(ValueError, match="preserved"):
        browser.desktop_entry(launcher, destination)
    assert destination.read_text() == "User selected a different command"


@pytest.mark.parametrize('branded', [False, True])
def test_launch_updates_only_the_exact_previous_generated_shortcut(tmp_path, branded):
    launcher = tmp_path / 'bin/amplifier'
    destination = tmp_path / 'apps/amplifier.desktop'
    destination.parent.mkdir()
    icon = destination.with_suffix('.png')
    if branded:
        icon.write_bytes((ROOT / 'amplifier_web/static/branding/icons/amplifier-icon-128.png').read_bytes())
    destination.write_text('[Desktop Entry]\nType=Application\nName=Amplifier\n'
                           'Comment=Open your local Amplifier host\n'
                           f'Exec="{launcher}" open\nTerminal=false\n'
                           f'Icon={icon if branded else "applications-development"}\nCategories=Development;\n')
    browser.desktop_entry(launcher, destination)
    assert 'Icon=applications-development' not in destination.read_text()
    assert f'Exec="{launcher}"\n' in destination.read_text()
    assert ' open\n' not in destination.read_text()
    before = destination.read_bytes(), icon.read_bytes()
    browser.desktop_entry(launcher, destination)
    assert (destination.read_bytes(), icon.read_bytes()) == before
    icon.write_bytes(b'User selected a different image')
    before = destination.read_bytes()
    with pytest.raises(ValueError, match='preserved'):
        browser.desktop_entry(launcher, destination)
    assert destination.read_bytes() == before
    assert icon.read_bytes() == b'User selected a different image'


@pytest.mark.parametrize('branded', [False, True])
@pytest.mark.parametrize('customization', ['command', 'comment', 'icon'])
def test_launch_migration_keeps_customized_old_shortcuts(tmp_path, branded, customization):
    launcher = tmp_path / 'bin/amplifier'
    destination = tmp_path / 'apps/amplifier.desktop'
    destination.parent.mkdir()
    icon = destination.with_suffix('.png')
    if branded:
        icon.write_bytes((ROOT / 'amplifier_web/static/branding/icons/amplifier-icon-128.png').read_bytes())
    original = ('[Desktop Entry]\nType=Application\nName=Amplifier\n'
                'Comment=Open your local Amplifier host\n'
                f'Exec="{launcher}" open\nTerminal=false\n'
                f'Icon={icon if branded else "applications-development"}\nCategories=Development;\n')
    edits = {'command': (' open\n', ' --no-open open\n'),
             'comment': ('Comment=Open your local Amplifier host', 'Comment=My work'),
             'icon': (f'Icon={icon if branded else "applications-development"}', 'Icon=my-icon')}
    original = original.replace(*edits[customization])
    destination.write_text(original)
    before_icon = icon.read_bytes() if branded else None
    with pytest.raises(ValueError, match='preserved'):
        browser.desktop_entry(launcher, destination)
    assert destination.read_text() == original
    assert (icon.read_bytes() if icon.exists() else None) == before_icon


@pytest.mark.parametrize('ready', [False, True])
def test_desktop_click_uses_normal_start_and_health_before_open(tmp_path, monkeypatch, ready):
    """Exercise the generated command through the CLI; OS service I/O is isolated."""
    from amplifier_web import cli, deployment_service as service, installation_health as health
    launcher = tmp_path / 'installed/bin/amplifier-unified'
    destination = tmp_path / 'apps/amplifier.desktop'
    browser.desktop_entry(launcher, destination)
    command = shlex.split(next(line.removeprefix('Exec=') for line in destination.read_text().splitlines()
                               if line.startswith('Exec=')))
    home = tmp_path / 'app'
    monkeypatch.setattr(cli.sys, 'platform', 'linux')
    # The stable installed launcher supplies its bound data folder to this CLI.
    monkeypatch.setattr(cli.sys, 'argv', [command[0], '--data-dir', str(home), *command[1:]])
    monkeypatch.setattr(service, 'managed', lambda folder: folder == home)
    monkeypatch.setattr(service, 'install', lambda *args: pytest.fail('Existing service must be reused'))
    monkeypatch.setattr(cli, '_open_browser', lambda *args, **kw: pytest.fail('Shortcut bypassed normal start'))
    calls = []
    def start(name, folder):
        assert name == 'start' and folder == home
        calls.append('start')
    async def status(folder, wait):
        assert folder == home and wait == 60 and calls == ['start']
        calls.append('health')
        return {'ok': ready, 'url': 'http://127.0.0.1:8941', 'message': 'Ready' if ready else 'Not ready'}
    monkeypatch.setattr(service, 'command', start)
    monkeypatch.setattr(health, 'status', status)
    monkeypatch.setattr(cli.webbrowser, 'open', lambda url: calls.append(url))
    if ready:
        cli.main()
    else:
        with pytest.raises(SystemExit):
            cli.main()
    assert calls == ['start', 'health'] + (['http://127.0.0.1:8941'] if ready else [])


def test_browser_guide_exports_only_existing_public_certificate(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    root = tmp_path / "installed"; root.mkdir()
    home = root / "app"; home.mkdir()
    network = prepare_consumer_network(home)
    result = browser.browser_guidance({"root": str(root), "home": str(home), "network": network})
    assert result["trustChanged"] is False and result["browserVerified"] is False
    assert Path(result["publicCertificate"]).read_bytes() == (home / "config/tls/ca.crt").read_bytes()
    assert "PRIVATE KEY" not in "".join(path.read_text() for path in (root / "browser-setup").iterdir())
    assert network["caFingerprint"] in Path(result["guide"]).read_text()


def test_adopted_browser_guide_keeps_the_existing_data_home_and_certificate(tmp_path):
    from amplifier_web.consumer_network import prepare_consumer_network
    root = tmp_path / "new-private-application"; root.mkdir()
    home = tmp_path / "existing-data"; home.mkdir()
    network = prepare_consumer_network(home)
    # Passive setup observation carries public identity, not every transport path.
    network.pop("caCertificate")
    certificate = (home / "config/tls/ca.crt").read_bytes()
    result = browser.browser_guidance({"root": str(root), "home": str(home), "network": network})
    assert Path(result["publicCertificate"]).read_bytes() == certificate
    assert (home / "config/tls/ca.crt").read_bytes() == certificate
    assert not (root / "app").exists()
    assert result["trustChanged"] is False


@pytest.mark.parametrize("origin", ["http://127.0.0.1:18462", "http://[::1]:18462"])
def test_retained_http_needs_no_certificate_guide_or_files(tmp_path, origin):
    root = tmp_path / "new-program"
    home = tmp_path / "old-data"
    network = {"mode": "retained-loopback-http", "origin": origin}
    assert browser.browser_guidance({"root": str(root), "home": str(home), "network": network}) is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("network", [
    {"origin": "http://127.0.0.1:8941"},
    {"mode": "retained-loopback-http", "origin": "https://127.0.0.1:8941"},
    {"mode": "retained-loopback-http", "origin": "http://remote.example:8941"},
    {"mode": "retained-loopback-http", "origin": "http://192.0.2.1:8941"},
    {"mode": "retained-loopback-http", "origin": "http://user@127.0.0.1:8941"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:8941/other"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:8941?other"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:8941#other"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:0"},
    {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:8941", "caFingerprint": "unexpected"},
    {"mode": "unknown", "origin": "https://127.0.0.1:8941"},
])
def test_only_explicit_valid_loopback_http_can_skip_certificate_guidance(tmp_path, network):
    with pytest.raises(ValueError):
        browser.browser_guidance({"root": str(tmp_path), "home": str(tmp_path / "home"), "network": network})
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("accepted", [True, False])
def test_installer_opens_local_trust_guide_before_secure_app_entry(tmp_path, monkeypatch, accepted):
    guide = tmp_path / "User's Amplifier #1" / "browser-setup/index.html"
    guide.parent.mkdir(parents=True)
    guide.write_text('<a href="https://localhost:8941">Open Amplifier after certificate setup</a>')
    calls = []

    def open_request(command, *, timeout):
        calls.append(command[-1])
        assert timeout == 60
        assert command[:3] == [setup["sys"].executable, "-B", "-I"]
        return SimpleNamespace(returncode=0 if accepted else 1)

    monkeypatch.setattr(setup["subprocess"], "run", open_request)
    assert browser.open_browser_setup(str(guide)) is accepted
    assert calls == [guide.as_uri()]
    assert calls[0].startswith("file://") and "%23" in calls[0]
    assert "https://" not in calls[0]


def test_root_installer_entry_refuses_before_creating_state(tmp_path, monkeypatch):
    monkeypatch.setattr(setup["os"], "getuid", lambda: 0, raising=False)
    with pytest.raises(ValueError, match="without sudo"):
        setup["main"](["--destination", str(tmp_path / "new")])
    assert not list(tmp_path.iterdir())


@pytest.fixture
def flow(tmp_path, monkeypatch):
    args = SimpleNamespace(adopt_existing=False, continue_setup=False, foreground=False, no_start=False, port=None)
    selected = {"delivery": {"sha256": "a" * 64}, "revision": "b" * 40,
                "version": "1.0.0", "target": "linux-aarch64"}
    destination = tmp_path / "absent-parent" / "installed"
    operation = {"id": "c" * 32, "root": str(destination)}
    requests = []
    responses = {
        "discover": {"schemaVersion": 1, "ok": True, "kind": "fresh", "selection": None,
                     "operation": None, "root": str(destination), "status": "available"},
        "prepare": {"schemaVersion": 1, "ok": True, "kind": "fresh", "status": "prepared",
                    "operation": operation, "canActivate": True},
        "activate": {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "ready",
                     "operation": operation, "service": {"ready": True}},
        "observe": {"schemaVersion": 1, "ok": False, "kind": "consumer", "status": "unknown",
                    "operation": operation},
    }
    def action(python, base, request):
        assert python == "included-python" and base == tmp_path
        requests.append(request)
        return responses[request["action"]]
    monkeypatch.setitem(setup["perform_setup"].__globals__, "setup_action", action)
    return SimpleNamespace(args=args, selected=selected, destination=destination, operation=operation,
                           requests=requests, responses=responses,
                           run=lambda: setup["perform_setup"]("included-python", tmp_path, selected, args, destination))


@pytest.mark.parametrize("mode", ["background", "no_start", "foreground"])
def test_fresh_entry_discovers_then_prepares_then_activates_exact_operation(flow, mode):
    if mode != "background":
        setattr(flow.args, mode, True)
    assert flow.run() is flow.responses["activate"]
    assert [item["action"] for item in flow.requests] == ["discover", "prepare", "activate"]
    assert flow.requests[0] == {"schemaVersion": 1, "action": "discover", "destination": str(flow.destination)}
    assert flow.requests[1]["selection"] is None
    assert flow.requests[1]["startup"] == (mode == "background")
    assert "port" not in flow.requests[1]  # An adoption must never receive a wrapper's default port.
    assert flow.requests[2] == {"schemaVersion": 1, "action": "activate", "operation": flow.operation}
    assert not flow.destination.parent.exists()


def test_script_adoption_preserves_opaque_witness_and_does_not_default_port(flow):
    witness = {"exact": "service-and-history-identity", "paths": {"home": "retained"}}
    flow.responses["discover"].update(kind="script", selection=witness)
    flow.args.adopt_existing = True
    flow.run()
    assert flow.requests[1]["selection"] is witness
    assert "port" not in flow.requests[1]
    assert "startup" not in flow.requests[1]
    assert not flow.destination.parent.exists()


@pytest.mark.parametrize("confirmation", ["noninteractive", "no", "yes"])
def test_script_adoption_requires_one_confirmation_before_effects(flow, monkeypatch, confirmation):
    flow.responses["discover"].update(kind="script", selection={"witness": "existing"})
    monkeypatch.setattr(setup["sys"].stdin, "isatty", lambda: confirmation != "noninteractive")
    answers = []
    def answer(prompt):
        answers.append(prompt)
        return confirmation
    monkeypatch.setitem(setup["perform_setup"].__globals__, "input", answer)
    result = flow.run()
    assert [item["action"] for item in flow.requests] == (
        ["discover", "prepare", "activate"] if confirmation == "yes" else ["discover"])
    assert len(answers) == (0 if confirmation == "noninteractive" else 1)
    assert result["ok"] == (confirmation == "yes")
    assert not flow.destination.parent.exists()


def test_explicit_adoption_does_not_silently_create_fresh_installation(flow):
    flow.args.adopt_existing = True
    assert flow.run()["ok"] is False
    assert [item["action"] for item in flow.requests] == ["discover"]


def test_existing_operation_is_only_observed_even_if_it_is_prepared(flow):
    flow.responses["discover"].update(operation=flow.operation, status="prepared", canActivate=True)
    assert flow.run() is flow.responses["observe"]
    assert flow.requests == [
        {"schemaVersion": 1, "action": "discover", "destination": str(flow.destination)},
        {"schemaVersion": 1, "action": "observe", "operation": flow.operation}]


@pytest.mark.parametrize("status", ["prepared", "waiting", "unknown", "activating"])
def test_explicit_continue_only_activates_a_confirmed_unattempted_operation(flow, status):
    flow.args.continue_setup = True
    flow.responses["discover"].update(operation=flow.operation)
    flow.responses["observe"].update(ok=True, status=status, canActivate=True)
    flow.run()
    expected = ["discover", "observe"] + (["activate"] if status in {"prepared", "waiting"} else [])
    assert [item["action"] for item in flow.requests] == expected
    assert all(item.get("operation", flow.operation) == flow.operation for item in flow.requests)


def test_unconfirmed_continue_does_not_create_a_new_operation(flow):
    flow.args.continue_setup = True
    assert flow.run()["ok"] is False
    assert [item["action"] for item in flow.requests] == ["discover"]


def test_existing_stopped_consumer_is_not_started_by_reopening_setup(flow):
    flow.responses["discover"].update(kind="consumer", status="stopped", service={"ready": False})
    assert flow.run() is flow.responses["discover"]
    assert [item["action"] for item in flow.requests] == ["discover"]


def test_explicit_repair_uses_existing_consumer_selection_and_preserves_start_intent(flow):
    flow.args.repair = True
    witness = {"identity": "existing-consumer"}
    flow.responses["discover"].update(kind="consumer", status="installed", selection=witness,
                                      service={"state": "stopped"}, canRepair=True)
    assert flow.run() is flow.responses["activate"]
    assert [row["action"] for row in flow.requests] == ["discover", "prepare", "activate"]
    assert flow.requests[1]["selection"] == witness
    assert "startup" not in flow.requests[1] and "port" not in flow.requests[1]


def test_repair_flag_cannot_replace_an_unknown_operation_or_create_fresh_install(flow):
    flow.args.repair = True
    result = flow.run()
    assert result["status"] == "waiting" and [r["action"] for r in flow.requests] == ["discover"]
    flow.requests.clear()
    flow.responses["discover"].update(kind="consumer", operation=flow.operation, status="unknown")
    assert flow.run() is flow.responses["observe"]
    assert [r["action"] for r in flow.requests] == ["discover", "observe"]


def test_explicit_restore_uses_original_operation_without_restarting_or_preparing(flow):
    flow.args.restore_previous = True
    flow.responses["discover"].update(kind="consumer", operation=flow.operation, status="unknown")
    flow.responses["rollback"] = {"ok": True, "status": "rolled-back", "serviceStarted": False}
    assert flow.run() is flow.responses["rollback"]
    assert flow.requests[-1] == {"schemaVersion": 1, "action": "rollback", "operation": flow.operation}
    assert [r["action"] for r in flow.requests] == ["discover", "observe", "rollback"]


@pytest.mark.parametrize("phase", ["discover", "prepare", "activate"])
def test_unknown_outcome_is_retained_without_replaying_or_following_effects(flow, phase):
    flow.responses[phase] = {"schemaVersion": 1, "ok": False, "status": "unknown", "operation": flow.operation}
    assert flow.run() is flow.responses[phase]
    assert [item["action"] for item in flow.requests] == ["discover", "prepare", "activate"][:
        ["discover", "prepare", "activate"].index(phase) + 1]


@pytest.mark.parametrize("outcome", ["timeout", "malformed", "schema", "exit"])
def test_unconfirmed_subprocess_outcome_has_one_attempt_and_keeps_handle(tmp_path, monkeypatch, outcome):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 600)
        return SimpleNamespace(returncode=1 if outcome == "exit" else 0, stdout=("not JSON" if outcome == "malformed" else
            json.dumps({"schemaVersion": True if outcome == "schema" else 1, "ok": True})))
    monkeypatch.setattr(setup["subprocess"], "run", run)
    operation = {"id": "a" * 32, "root": str(tmp_path / "installed")}
    result = setup["setup_action"]("included-python", tmp_path,
        {"schemaVersion": 1, "action": "activate", "operation": operation})
    assert len(calls) == 1
    assert result["status"] == "unknown" and result["ok"] is False
    assert result["operation"] is operation
    assert result["root"] == operation["root"]
    assert (tmp_path / "setup-activate.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("mode,existing_ready", [("--no-start", False), ("--foreground", False), ("--foreground", True), (None, False)])
@pytest.mark.parametrize("completion_failed", [False, True])
def test_install_only_keeps_service_and_completion_outcomes(tmp_path, monkeypatch, mode, existing_ready, completion_failed):
    scope = setup["main"].__globals__
    monkeypatch.setitem(scope, "__file__", str(tmp_path / "setup.py"))
    monkeypatch.setattr(browser, "browser_guidance", lambda result: {"guide": str(tmp_path / "guide.html")})
    monkeypatch.setattr(browser, "desktop_entry", lambda *args: str(tmp_path / "shortcut.desktop"))
    monkeypatch.setenv("DISPLAY", ":8")
    monkeypatch.setitem(scope, "finish_setup", lambda python, result, args: browser.finish(
        result, headless=args.headless, no_open=args.no_open or args.no_start or args.foreground) if not completion_failed else {
            **result, "ok": False, "completion": {"status": "unknown"}, "message": "Amplifier is installed; completion needs attention."})
    monkeypatch.setattr(setup["os"], "getuid", lambda: 1000, raising=False)
    machine = setup["platform"].machine().lower()
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    selected = {"target": "linux-" + machine, "version": "1.0.0", "revision": "a" * 40,
                "delivery": {"sha256": "b" * 64, "manifestSha256": "c" * 64}}
    (tmp_path / "delivery.json").write_text(json.dumps(selected))
    monkeypatch.setattr(setup["runpy"], "run_path", lambda *args: {
        "stage_archive": lambda *args, **kwargs: {"python": "included-python"}})
    launcher = str(tmp_path / "installed/bin/amplifier-unified")
    outcome = {"schemaVersion": 1, "ok": True, "status": "ready" if existing_ready else "installed", "canActivate": False,
               "launcher": launcher, "network": {"origin": "https://localhost:8941"},
               "service": {"requested": existing_ready, "ready": existing_ready}}
    monkeypatch.setitem(scope, "perform_setup", lambda *args: dict(outcome))
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(setup["subprocess"], "run", run)
    result = tmp_path / "result.json"
    args = [mode] if mode else []
    assert setup["main"]([*args, "--result", str(result)]) == (1 if completion_failed else 0)
    assert commands == ([[launcher, "serve"]] if mode == "--foreground" and not existing_ready and not completion_failed else [])
    recorded = json.loads(result.read_bytes())
    assert recorded["service"]["ready"] is existing_ready
    assert recorded["status"] == ("ready" if existing_ready else "installed")
    assert "browserLaunchRequested" not in recorded
    assert recorded["ok"] is not completion_failed
    if completion_failed:
        assert recorded["completion"] == {"status": "unknown"}


@pytest.mark.parametrize("status, flags, opened", [
    ("ready", [], True), ("ready", ["--no-open"], False), ("ready", ["--headless"], False),
    ("installed", [], False), ("unknown", [], False),
])
def test_retained_http_entry_opens_only_ready_local_address_without_trust_steps(
        tmp_path, monkeypatch, capsys, status, flags, opened):
    scope = setup["main"].__globals__
    monkeypatch.setitem(scope, "__file__", str(tmp_path / "setup.py"))
    monkeypatch.setattr(browser, "desktop_entry", lambda *args: str(tmp_path / "shortcut.desktop"))
    monkeypatch.setenv("DISPLAY", ":8")
    monkeypatch.setitem(scope, "finish_setup", lambda python, result, args: browser.finish(
        result, headless=args.headless, no_open=args.no_open or args.no_start or args.foreground))
    monkeypatch.setattr(setup["os"], "getuid", lambda: 1000, raising=False)
    machine = setup["platform"].machine().lower()
    machine = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    selected = {"target": "linux-" + machine, "version": "1.0.0", "revision": "a" * 40,
                "delivery": {"sha256": "b" * 64, "manifestSha256": "c" * 64}}
    (tmp_path / "delivery.json").write_text(json.dumps(selected))
    monkeypatch.setattr(setup["runpy"], "run_path", lambda *args: {
        "stage_archive": lambda *args, **kwargs: {"python": "included-python"}})
    network = {"mode": "retained-loopback-http", "origin": "http://127.0.0.1:18462"}
    outcome = {"schemaVersion": 1, "ok": True, "kind": "script", "status": status,
               "root": str(tmp_path / "installed"), "home": str(tmp_path / "existing"),
               "launcher": str(tmp_path / "installed/bin/amplifier-unified"), "network": network,
               "operation": {"id": "d" * 32, "root": str(tmp_path / "installed")},
               "service": {"requested": status != "installed", "ready": status == "ready"}}
    monkeypatch.setitem(scope, "perform_setup", lambda *args: dict(outcome))
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(setup["subprocess"], "run", run)
    result = tmp_path / "result.json"
    assert setup["main"]([*flags, "--result", str(result)]) == (1 if status == "unknown" else 0)
    recorded = json.loads(result.read_bytes())
    assert recorded["network"] == network and recorded["operation"] == outcome["operation"]
    assert recorded["status"] == status
    assert "browserSetup" not in recorded and "browserTrustVerified" not in recorded
    if opened:
        assert recorded["browserLaunchRequested"] is True and recorded["browserEntry"] == "local-address"
        assert len(commands) == 1 and commands[0][-1] == network["origin"]
    else:
        assert not commands and "browserLaunchRequested" not in recorded
    assert not (tmp_path / "installed").exists() and not (tmp_path / "existing").exists()
    text = capsys.readouterr().out
    assert "certificate" not in text and "trust" not in text and "Secure address" not in text


@pytest.mark.parametrize("answer", ["noninteractive", "no", "yes"])
@pytest.mark.parametrize("adopt_existing", [False, True])
def test_shared_privacy_and_migration_have_one_explicit_combined_confirmation(
        flow, monkeypatch, capsys, answer, adopt_existing):
    privacy = {"path": str(flow.destination.parent / ".amplifier"), "mode": "0o775"}
    witness = {"identity": "selected-original-service-and-folder"}
    flow.responses["discover"].update(kind="script", selection=witness, sharedFolderPrivacy=privacy)
    flow.args.adopt_existing = adopt_existing
    monkeypatch.setattr(setup["sys"].stdin, "isatty", lambda: answer != "noninteractive")
    prompts = []

    def confirm(prompt):
        prompts.append(prompt)
        return answer

    monkeypatch.setitem(setup["perform_setup"].__globals__, "input", confirm)
    result = flow.run()
    assert len(prompts) == (0 if answer == "noninteractive" else 1)
    assert [request["action"] for request in flow.requests] == (
        ["discover", "prepare", "activate"] if answer == "yes" else ["discover"])
    if answer == "yes":
        assert flow.requests[1]["makeSharedPrivate"] is True
        assert flow.requests[1]["selection"] is witness
        assert "startup" not in flow.requests[1] and "port" not in flow.requests[1]
    else:
        assert result["ok"] is False and result["status"] == "waiting"
        if answer == "noninteractive":
            assert "--adopt-existing --make-shared-private" in result["message"]
    text = capsys.readouterr().out
    assert privacy["path"] in text
    assert "ownership" in text and "chats" in text and "settings" in text
    assert not flow.destination.parent.exists()


def test_explicit_private_adoption_flags_need_no_second_prompt(flow, monkeypatch):
    flow.responses["discover"].update(kind="script", selection={"identity": "owned"},
        sharedFolderPrivacy={"path": str(flow.destination.parent / ".amplifier"), "mode": "0o775"})
    flow.args.adopt_existing = flow.args.make_shared_private = True
    monkeypatch.setattr(setup["sys"].stdin, "isatty", lambda: False)
    monkeypatch.setitem(setup["perform_setup"].__globals__, "input", lambda *a: pytest.fail("Explicit consent prompted again"))
    assert flow.run() is flow.responses["activate"]
    assert [item["action"] for item in flow.requests] == ["discover", "prepare", "activate"]
    assert flow.requests[1]["makeSharedPrivate"] is True


def test_permission_flag_without_adoption_refuses_before_loading_or_creating_state(tmp_path, monkeypatch):
    monkeypatch.setattr(setup["os"], "getuid", lambda: 1000, raising=False)
    with pytest.raises(ValueError, match="with --adopt-existing"):
        setup["main"](["--make-shared-private", "--destination", str(tmp_path / "new")])
    assert not list(tmp_path.iterdir())


def test_reopened_unknown_permission_operation_is_only_observed_even_with_new_consent(flow, monkeypatch):
    flow.args.adopt_existing = flow.args.make_shared_private = True
    flow.args.continue_setup = True
    flow.responses["discover"].update(kind="script", operation=flow.operation, status="unknown",
        sharedFolderPrivacy={"path": str(flow.destination.parent / ".amplifier"), "status": "unknown"})
    monkeypatch.setitem(setup["perform_setup"].__globals__, "input", lambda *a: pytest.fail("Unknown operation prompted for a replay"))
    assert flow.run() is flow.responses["observe"]
    assert [item["action"] for item in flow.requests] == ["discover", "observe"]
    assert not flow.destination.parent.exists()
