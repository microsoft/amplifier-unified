"""Windows doctor rows, CLI exit codes and limited output encodings."""
import io
import json
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import installation_health as health


PASSWORD = "An Amplifier password is set."
NO_PASSWORD = ("No Amplifier password is set. Open Amplifier on this PC with: amplifier-unified open. "
               "To set a password, run: amplifier-unified browsers password.")
UNREADABLE = ("Amplifier could not read the saved sign-in record. "
              "To set a new password, run: amplifier-unified browsers password.")


@pytest.fixture
def setup_helper(tmp_path, monkeypatch):
    """Setup's layout and a fresh terminal with no uv. No helper is executed."""
    from amplifier_web import auth, deployment, host_dependencies as tools, tls, windows_cli_path
    import shutil
    root = tmp_path / "installed app"
    home = root / "app"
    home.mkdir(parents=True)
    (root / "consumer-install.json").write_text("{}")
    helper = root / "uv" / "uv.exe"
    helper.parent.mkdir()
    helper.write_bytes(b"MZ")
    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("PATH", "fresh-terminal-path")
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "git.exe" if name == "git" else None)
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {"tls": {"method": "none"}})
    monkeypatch.setattr(tls, "ssl_context", lambda *args: None)
    monkeypatch.setattr(auth, "read_sign_in_key", lambda home: None)
    monkeypatch.setattr(windows_cli_path, "doctor", lambda home: {"ok": True, "message": "Command is on PATH"})
    return root, home, helper


def test_setup_helper_matches_host_and_doctor_without_a_path_addition(setup_helper, monkeypatch, capsys):
    from contextlib import nullcontext
    import os
    from amplifier_web import application_generations, cli, host_dependencies as tools, windows_consumer, windows_files
    root, home, helper = setup_helper
    before = os.environ["PATH"]
    # The actual launcher environment uses this fixed path, as validated by
    # windows_consumer.installation. Only the native directory checks are replaced.
    monkeypatch.setattr(windows_files, "directory", lambda *a, **kw: nullcontext())
    env = windows_consumer.environment(root, {"uv": str(helper), "git": str(root / "git/cmd/git.exe")})
    assert env["PATH"].split(os.pathsep)[0] == str(helper.parent)
    assert tools.require_uv() == str(helper)  # Same reader in the running host.
    # An explicit data folder must win over a different host's environment.
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(root / "other/app"))
    assert tools.require_uv(home) == str(helper)
    assert health.doctor(home)["checks"][0] == {"ok": True, "message": "Setup helper is available"}
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(tools, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "_data_dir", lambda path: home)
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "--data-dir", str(home), "doctor", "--json"])
    assert cli.main() is None
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert os.environ["PATH"] == before


@pytest.mark.parametrize("missing", ["marker", "helper"])
def test_missing_setup_helper_still_fails_the_doctor_row(setup_helper, missing):
    from amplifier_web import host_dependencies as tools
    root, home, helper = setup_helper
    (root / "consumer-install.json" if missing == "marker" else helper).unlink()
    with pytest.raises(tools.MissingHostDependency, match="Run the Amplifier installer again as the same user"):
        tools.require_uv(home)
    value = health.doctor(home)
    assert value["ok"] is False and value["checks"][0]["ok"] is False
    assert "Run the Amplifier installer again as the same user" in value["checks"][0]["message"]


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
@pytest.mark.parametrize("on_path", [True, False])
def test_hand_built_and_posix_helper_search_is_unchanged(tmp_path, monkeypatch, platform, on_path):
    import os
    import shutil
    from amplifier_web import host_dependencies as tools
    home = tmp_path / "app"
    # Linux/macOS must ignore even a Windows layout. Hand-built Windows has no marker.
    (tmp_path / "uv").mkdir()
    (tmp_path / "uv/uv.exe").write_bytes(b"MZ")
    if platform != "win32":
        (tmp_path / "consumer-install.json").write_text("{}")
    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    monkeypatch.setenv("PATH", "unchanged-path")
    monkeypatch.setattr(tools, "tool_path", lambda: "old-tool-path")
    calls = []

    def which(name, **kw):
        calls.append((name, kw))
        return "path-uv" if on_path else None
    monkeypatch.setattr(shutil, "which", which)
    if on_path:
        assert tools.require_uv(home) == "path-uv"
    else:
        with pytest.raises(tools.MissingHostDependency):
            tools.require_uv(home)
    assert calls == [("uv", {})] + ([] if on_path else [("uv", {"path": "old-tool-path"})])
    assert os.environ["PATH"] == "unchanged-path"


def test_native_fixture_uses_only_machine_and_user_registry_path(monkeypatch):
    from contextlib import nullcontext
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "doctor_native_fixture", Path(__file__).parent / "fixtures/windows_start_again_native.py")
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    values = {1: (r"%SystemRoot%\System32;C:\machine", 2),
              2: (r"%USERPROFILE%\bin;C:\user", 2)}
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2, REG_SZ=1, REG_EXPAND_SZ=2,
        OpenKey=lambda hive, path: nullcontext(hive), QueryValueEx=lambda hive, name: values[hive]))
    env = {"Path": "old process path", "SystemRoot": r"C:\Windows", "USERPROFILE": r"C:\MadeUp"}
    assert native.registry_terminal_path(env) == r"C:\Windows\System32;C:\machine;C:\MadeUp\bin;C:\user"
    assert env["Path"] == "old process path"


@pytest.fixture
def doctor_home(tmp_path, monkeypatch):
    from amplifier_web import auth, deployment, host_dependencies, tls, windows_cli_path
    import shutil
    state = {"record": None, "signedOut": 0, "tlsError": None}
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32", stdout=sys.stdout))
    monkeypatch.setattr(host_dependencies, "require_uv", lambda home=None: "uv.exe")
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: "git.exe")
    monkeypatch.setattr(deployment, "load_server_config", lambda home: {"tls": {"method": "ca"}})
    monkeypatch.setattr(windows_cli_path, "doctor", lambda home: {"ok": True, "message": "Command is on PATH"})
    monkeypatch.setattr(tls, "_WINDOWS", True)

    def read(home):
        assert home == tmp_path
        if isinstance(state["record"], Exception):
            raise state["record"]
        return state["record"]

    def context(*args):
        if state["tlsError"]:
            raise state["tlsError"]
    monkeypatch.setattr(auth, "read_sign_in_key", read)
    monkeypatch.setattr(auth, "saved_sign_out", lambda home: state["signedOut"])
    monkeypatch.setattr(tls, "ssl_context", context)
    return tmp_path, state


@pytest.mark.parametrize("record,signed_out,ok,message", [
    ((200, "scrypt 15 8 1 " + "a" * 32 + " " + "b" * 64), 0, True, PASSWORD),
    (None, 0, True, NO_PASSWORD),
    ((200, "c" * 64), 0, True, "An Amplifier sign-in key is set."),
    ((200, "scrypt hidden"), 200, True, NO_PASSWORD),
    (PermissionError("secret username and record"), 0, False, UNREADABLE),
    (ValueError("secret malformed record"), 0, False, UNREADABLE),
])
def test_windows_doctor_sign_in_rows_and_cli_exit(doctor_home, monkeypatch, capsys,
                                                record, signed_out, ok, message):
    from amplifier_web import application_generations, cli, host_dependencies
    home, state = doctor_home
    state.update(record=record, signedOut=signed_out)
    value = health.doctor(home)
    assert value["ok"] is ok
    assert len(value["checks"]) == 6
    assert value["checks"][4] == {"ok": ok, "message": message}
    assert value["checks"][5] == {"ok": True, "message": "Secure connection is configured"}
    assert not any("pending" in row["message"] or "unqualified" in row["message"] for row in value["checks"])
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "_data_dir", lambda path: home)
    monkeypatch.setattr(sys, "argv", ["amplifier-unified", "doctor", "--json"])
    if ok:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as ended:
            cli.main()
        assert ended.value.code == 1
    output = capsys.readouterr().out
    assert json.loads(output) == value
    assert "secret" not in output and "scrypt" not in output


def test_windows_doctor_keeps_a_real_certificate_failure(doctor_home):
    home, state = doctor_home
    state["tlsError"] = ValueError("Invalid Windows TLS leaf certificate/key/CA chain")
    value = health.doctor(home)
    assert value["ok"] is False
    assert value["checks"][-1]["ok"] is False
    assert value["checks"][-1]["message"] == (
        "The connection certificate needs attention. Check your TLS settings.")


@pytest.mark.parametrize("encoding", ["cp1252", "ascii", "utf-8"])
def test_doctor_marks_fit_the_output_encoding(monkeypatch, encoding):
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    monkeypatch.setattr(health, "sys", SimpleNamespace(stdout=stream))
    monkeypatch.setattr(sys, "stdout", stream)
    health.display({"checks": [{"ok": True, "message": "Ready"}, {"ok": False, "message": "Needs repair"}]})
    stream.flush()
    output = stream.buffer.getvalue().decode(encoding).replace("\r\n", "\n")
    if encoding == "utf-8":
        assert output == "Amplifier Unified · Installation check\n✓ Ready\n• Needs repair\n"
    else:
        assert output == "Amplifier Unified - Installation check\n[ok] Ready\n[!] Needs repair\n"


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
@pytest.mark.parametrize("as_json", [False, True])
def test_windows_cli_protects_both_streams_before_any_command(monkeypatch, encoding, as_json):
    from amplifier_web import cli, host_dependencies
    out = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    err = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stdout=out, stderr=err, argv=[]))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    text = "A folder: \u65e5\u672c"

    def output_and_end():
        # Runs before dispatch, so this also protects help, errors and commands
        # other than doctor. JSON uses its normal ASCII escapes.
        print(json.dumps({"message": text}) if as_json else text)
        print(text, file=sys.stderr)
        raise SystemExit(0)
    monkeypatch.setattr(host_dependencies, "prepare_environment", output_and_end)
    with pytest.raises(SystemExit) as ended:
        cli.main()
    assert ended.value.code == 0
    out.flush(), err.flush()
    output = out.buffer.getvalue().decode(encoding)
    assert (json.loads(output)["message"] == text) if as_json else "\\u65e5\\u672c" in output
    assert "\\u65e5\\u672c" in err.buffer.getvalue().decode(encoding)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("pam_ready", [True, False])
def test_posix_doctor_rows_output_and_exit_are_unchanged(doctor_home, monkeypatch, capsys, platform, pam_ready):
    from amplifier_web import application_generations, auth, cli, host_dependencies
    import builtins
    home, _ = doctor_home
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform=platform, stdout=sys.stdout))
    monkeypatch.setattr(auth, "read_sign_in_key", lambda home: pytest.fail("No Windows record on POSIX"))
    original = builtins.__import__

    def imports(name, *args, **kwargs):
        if name == "pam":
            if not pam_ready:
                raise ImportError("missing")
            return SimpleNamespace(authenticate=lambda: True)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", imports)
    value = health.doctor(home)
    assert value["ok"] is pam_ready
    assert [row["message"] for row in value["checks"]] == [
        "Setup helper is available", "Component download support is available", "Settings are valid",
        ("Sign-in support is available" if pam_ready else
         "Sign-in support needs repair. Try amplifier-unified reset."), "Secure connection is configured"]
    health.display(value)
    assert capsys.readouterr().out == (
        "Amplifier Unified · Installation check\n✓ Setup helper is available\n"
        "✓ Component download support is available\n✓ Settings are valid\n"
        + ("✓ Sign-in support is available\n" if pam_ready else
           "• Sign-in support needs repair. Try amplifier-unified reset.\n")
        + "✓ Secure connection is configured\n")
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "_data_dir", lambda path: home)
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=platform, argv=["amplifier-unified", "doctor"]))
    monkeypatch.setattr(sys, "argv", cli.sys.argv)
    if pam_ready:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as ended:
            cli.main()
        assert ended.value.code == 1