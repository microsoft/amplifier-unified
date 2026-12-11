"""Windows doctor rows, CLI exit codes and limited output encodings."""
import io
import json
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import installation_health as health


PASSWORD = "An Amplifier password is set."
NO_PASSWORD = ("No Amplifier password is set. Open Amplifier on this PC with: amplifier open. "
               "To set a password, run: amplifier browsers password.")
UNREADABLE = ("Amplifier could not read the saved sign-in record. "
              "Run: amplifier browsers sign-out. Then run: amplifier browsers password. "
              "If a step fails, ask for help with this report.")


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
    (RuntimeError("secret closed reader"), 0, False, UNREADABLE),
    (NotImplementedError("secret unsupported file system"), 0, False, UNREADABLE),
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


@pytest.mark.parametrize("error_type", [OSError, ValueError, RuntimeError, NotImplementedError])
def test_sign_out_read_errors_are_failed_rows(doctor_home, monkeypatch, error_type):
    from amplifier_web import auth
    home, state = doctor_home
    state["record"] = (200, "c" * 64)

    def unreadable(home):
        raise error_type("secret read detail")
    monkeypatch.setattr(auth, "saved_sign_out", unreadable)
    value = health.doctor(home)
    assert value["ok"] is False
    assert value["checks"][4] == {"ok": False, "message": UNREADABLE}
    assert "secret" not in json.dumps(value)


@pytest.mark.parametrize("fault", ["sign-in record", "sign-out record", "unreadable record"])
def test_named_repair_commands_fix_malformed_records(tmp_path, monkeypatch, capsys, fault):
    """Real command handlers and record parsing; portable file storage, made-up data."""
    import getpass
    import os
    import shutil
    from amplifier_web import application_generations, auth, browser_entry, cli, deployment
    from amplifier_web import host_dependencies, tls, windows_cli_path
    home = tmp_path / "made-up-install"
    # Use the portable file reader/writer, not the native Windows ownership boundary.
    monkeypatch.setattr(auth, "_WINDOWS", False)
    monkeypatch.setattr(deployment, "_WINDOWS", False)
    if os.name == "nt":
        monkeypatch.setattr(os, "fchmod", lambda *args: None, raising=False)
    monkeypatch.setattr(browser_entry, "is_windows", lambda: True)
    monkeypatch.setattr(getpass, "getpass", lambda prompt: "made-up-password-for-this-test")
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    monkeypatch.setattr(cli, "_data_dir", lambda path: home)

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["amplifier-unified", *args])
        return cli.main()

    assert command("browsers", "password", "--username", "MadeUp") is None
    path = auth._epoch_path(home) if fault == "sign-out record" else auth._sign_in_key_path(home)
    if fault == "unreadable record":
        # A read refusal on the old file; the real commands replace that file.
        # This is an I/O seam, not native Windows permission qualification.
        from pathlib import Path
        previous = path.stat().st_ino
        original = Path.read_bytes
        refused = [True]
        def read_bytes(target):
            if target == path and refused[0]:
                if target.stat().st_ino == previous:
                    raise PermissionError("made-up read refusal")
                refused[0] = False  # Later replacement can reuse the original inode.
            return original(target)
        monkeypatch.setattr(Path, "read_bytes", read_bytes)
    else:
        path.write_bytes(b"not a record\n")
    if fault == "sign-out record":
        with pytest.raises(SystemExit, match="could not confirm"):
            command("browsers", "password")  # The old row's lone step fails.
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(host_dependencies, "require_uv", lambda home=None: "uv.exe")
    monkeypatch.setattr(shutil, "which", lambda *a, **kw: "git.exe")
    monkeypatch.setattr(windows_cli_path, "doctor", lambda home: {"ok": True, "message": "On PATH"})
    monkeypatch.setattr(tls, "ssl_context", lambda *a: None)
    monkeypatch.setattr(tls, "certificate_checks", lambda *a: [])
    assert health.doctor(home)["checks"][4] == {"ok": False, "message": UNREADABLE}
    assert command("browsers", "sign-out") is None
    assert command("browsers", "password") is None
    assert health.doctor(home)["checks"][4] == {"ok": True, "message": PASSWORD}
    assert auth.read_sign_in_key(home)[0] > auth.saved_sign_out(home)
    output = capsys.readouterr().out
    assert "made-up-password-for-this-test" not in output and "scrypt" not in output


@pytest.mark.parametrize("encoding", ["cp1252", "ascii", "utf-8"])
def test_doctor_marks_fit_the_output_encoding(monkeypatch, encoding):
    stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    monkeypatch.setattr(health, "sys", SimpleNamespace(stdout=stream))
    monkeypatch.setattr(sys, "stdout", stream)
    health.display({"checks": [{"ok": True, "message": "Ready"}, {"ok": False, "message": "Needs repair"}]})
    stream.flush()
    output = stream.buffer.getvalue().decode(encoding).replace("\r\n", "\n")
    if encoding == "utf-8":
        assert output == "Amplifier · Installation check\n✓ Ready\n• Needs repair\n"
    else:
        assert output == "Amplifier - Installation check\n[ok] Ready\n[!] Needs repair\n"


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("command", ["doctor", "service status"])
@pytest.mark.parametrize("ok", [True, False])
def test_windows_reports_escape_text_and_keep_json_valid(tmp_path, monkeypatch, encoding, as_json, command, ok):
    from amplifier_web import application_generations, cli, host_dependencies
    # A real file, with the same strict text encoding as a Windows pipe.
    out = (tmp_path / "report.txt").open("w", encoding=encoding, errors="strict")
    err = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    argv = ["amplifier-unified", *command.split(), "--verbose", *(["--json"] if as_json else [])]
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stdout=out, stderr=err, argv=argv))
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32", stdout=out))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "_data_dir", lambda path: tmp_path)
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    text = "Folder \u65e5\u672c\U0001f680"
    result = {"ok": ok, "checks": [{"ok": ok, "message": text, "detail": text}]} if command == "doctor" else {
        "ok": ok, "message": text, "detail": text, "nextStep": text}

    def report(*args, **kwargs):
        assert out.errors == err.errors == "backslashreplace"
        print(text, file=sys.stderr)
        return result
    monkeypatch.setattr(health, "doctor", report)
    async def status(*args, **kwargs):
        return report()
    monkeypatch.setattr(health, "status", status)
    monkeypatch.setattr(cli, "_doctor_details", lambda home: print(text))
    from amplifier_web import deployment_service
    monkeypatch.setattr(deployment_service, "command", lambda *a: print(text))
    if ok:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as ended:
            cli.main()
        assert ended.value.code == 1
    out.flush()
    output = (tmp_path / "report.txt").read_text(encoding=encoding)
    if as_json:
        assert output.isascii()
        assert json.loads(output) == result
        # JSON's own surrogate pair, never the codec's invalid JSON \U escape.
        assert "\\ud83d\\ude80" in output and "\\U0001f680" not in output
    else:
        assert "\\u65e5\\u672c\\U0001f680" in output and "Traceback" not in output
        if command == "doctor":
            assert ("[ok]" if ok else "[!]") in output
    err.flush()
    assert "\\u65e5\\u672c\\U0001f680" in err.buffer.getvalue().decode(encoding)


@pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
@pytest.mark.parametrize("command", ["doctor", "service status"])
def test_report_json_needs_no_stream_error_fallback(monkeypatch, encoding, command):
    out = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors="strict")
    monkeypatch.setattr(sys, "stdout", out)
    value = {"ok": False, "message": "Folder \u65e5\U0001f680"}
    if command == "doctor":
        value["checks"] = [{"ok": False, "message": value["message"], "detail": value["message"]}]
    health.display(value, as_json=True)
    out.flush()
    assert out.errors == "strict"
    raw = out.buffer.getvalue()
    assert raw.isascii() and json.loads(raw) == value


@pytest.mark.parametrize("command", ["doctor", "service status"])
@pytest.mark.parametrize("refusal", ["after read", "ValueError"])
@pytest.mark.parametrize("ok", [True, False])
def test_report_json_keeps_a_stream_that_refuses_reconfigure(tmp_path, monkeypatch, command, refusal, ok):
    from amplifier_web import application_generations, cli, host_dependencies
    if refusal == "after read":
        out = io.TextIOWrapper(io.BytesIO(b"x"), encoding="utf-8")
        assert out.read(1) == "x" and out.writable()
        with pytest.raises(io.UnsupportedOperation):
            out.reconfigure(errors="backslashreplace")
    else:
        class RefusesChange(io.TextIOWrapper):
            def reconfigure(self, **kwargs):
                raise ValueError("The stream does not allow a change")
        out = RefusesChange(io.BytesIO(), encoding="utf-8")
        with pytest.raises(ValueError):
            out.reconfigure(errors="backslashreplace")
    start = out.tell()
    err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    argv = ["amplifier-unified", *command.split(), "--json"]
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stdout=out, stderr=err, argv=argv))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "_data_dir", lambda path: tmp_path)
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    value = {"ok": ok, "message": "Folder \u65e5\U0001f680"}
    if command == "doctor":
        value["checks"] = [{"ok": ok, "message": value["message"]}]
    monkeypatch.setattr(health, "doctor", lambda home: value)
    async def status(*args, **kwargs):
        return value
    monkeypatch.setattr(health, "status", status)
    if ok:
        assert cli.main() is None
    else:
        with pytest.raises(SystemExit) as ended:
            cli.main()
        assert ended.value.code == 1
    out.flush()
    assert out.encoding == "utf-8" and out.errors == "strict"
    assert json.loads(out.buffer.getvalue()[start:]) == value


@pytest.mark.parametrize("command", ["run", "continue", "access"])
@pytest.mark.parametrize("errors", ["replace", "strict"])
def test_other_command_json_keeps_main_bytes_and_caller_policy(tmp_path, monkeypatch, command, errors):
    """Real CLI and headless code, fake HTTP replies. No host or model is called."""
    from amplifier_web import application_generations, auth, cli, deployment, headless, host_dependencies
    from amplifier_web import settings_migration
    from amplifier_web.host import config as host_config
    text = "Unicode answer \U0001f680"
    access_value = {"mode": text}

    class Reply:
        status = 200
        def __init__(self, value):
            self.value = value
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return self.value

    class Client:
        def __init__(self, **kwargs):
            self.sent, self.reads = None, 0
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        def get(self, url, **kwargs):
            if url.endswith("/api/health"):
                return Reply({"app": "amplifier-unified", "dataIdentity": "fixture"})
            messages = []
            if self.sent:
                self.reads += 1
                messages = [{"role": "user", "text": "made-up", "inputId": self.sent}]
                if self.reads > 1:
                    messages.append({"role": "assistant", "text": text})
            return Reply({"sessions": [{"id": "s", "status": "idle", "messages": messages}],
                          "settings": {"bundle": "fixture"}})
        def post(self, url, json):
            if json["action"] == "conversation.send":
                self.sent = json["id"]
            return Reply({"result": access_value})

    argv = ["amplifier-unified", command, "--output-format", "json"]
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors=errors, newline="\n")
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors=errors, newline="\n")
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32", stdout=out, stderr=err, argv=argv))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(cli, "_parse", lambda: SimpleNamespace(
        command=command, data_dir=str(tmp_path), workspace=str(tmp_path), port=1, resume="s",
        prompt="made-up", bundle=None, provider=None, model=None, max_tokens=None, timeout=3,
        output_format="json", access=None, scope="app", session=None, mode="status", json=True))
    monkeypatch.setattr(cli, "_data_dir", lambda path: tmp_path)
    monkeypatch.setattr(cli, "_server_overrides", lambda args: {})
    monkeypatch.setattr(host_dependencies, "prepare_environment", lambda: None)
    monkeypatch.setattr(application_generations, "delegate", lambda: None)
    monkeypatch.setattr(deployment, "load_server_config", lambda *a, **kw: {
        "port": 1, "tls": {"method": "none"}, "public_origins": []})
    monkeypatch.setattr(settings_migration, "migrate_settings", lambda *a: None)
    monkeypatch.setattr(host_config, "load_config", lambda *a: None)
    monkeypatch.setattr(auth, "control_token", lambda *a: "made-up")
    monkeypatch.setattr(auth, "data_identity", lambda *a: "fixture")
    monkeypatch.setattr(headless.aiohttp, "ClientSession", Client)
    with pytest.raises(SystemExit) as ended:
        cli.main()
    assert ended.value.code == (0 if errors == "replace" else 1)
    assert (out.errors, err.errors) == (errors, errors)
    out.flush(), err.flush()
    if errors == "replace":
        value = access_value if command == "access" else {"sessionId": "s", "response": text, "usage": None}
        # The exact unchanged headless serializer at main. The caller's codec
        # replaces the non-BMP character with ?, rather than making invalid JSON.
        expected = (json.dumps(value, ensure_ascii=False) + "\n").encode("cp1252", "replace")
        assert out.buffer.getvalue() == expected
        assert json.loads(expected) == json.loads(json.dumps(value).replace("\\ud83d\\ude80", "?"))
    else:
        assert out.buffer.getvalue() == b""
        assert "codec can't encode character" in err.buffer.getvalue().decode("cp1252")


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("pam_ready", [True, False])
def test_posix_doctor_keeps_checks_and_directs_installer_repair(doctor_home, monkeypatch, capsys, platform, pam_ready):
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
         "Sign-in support needs repair. Run the Amplifier installer again using this account."),
        "Secure connection is configured"]
    health.display(value)
    assert capsys.readouterr().out == (
        "Amplifier · Installation check\n✓ Setup helper is available\n"
        "✓ Component download support is available\n✓ Settings are valid\n"
        + ("✓ Sign-in support is available\n" if pam_ready else
           "• Sign-in support needs repair. Run the Amplifier installer again using this account.\n")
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