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
def doctor_home(tmp_path, monkeypatch):
    from amplifier_web import auth, deployment, host_dependencies, tls, windows_cli_path
    import shutil
    state = {"record": None, "signedOut": 0, "tlsError": None}
    monkeypatch.setattr(health, "sys", SimpleNamespace(platform="win32", stdout=sys.stdout))
    monkeypatch.setattr(host_dependencies, "require_uv", lambda: "uv.exe")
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