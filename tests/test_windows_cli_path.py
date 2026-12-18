"""Portable command content, lossless PATH edits, opt-out and failure controls."""
from contextlib import contextmanager, nullcontext
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import windows_cli_path as commands

# Mutations run the same tests on an isolated copy, never on the source module.
if os.environ.get("CLI_PATH_MUTANT"):
    spec = importlib.util.spec_from_file_location(
        "amplifier_web.windows_cli_path", os.environ["CLI_PATH_MUTANT"])
    commands = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(commands)
    import amplifier_web
    sys.modules[spec.name] = commands
    amplifier_web.windows_cli_path = commands


@pytest.mark.parametrize("value,kind", [
    ("", 1), ("", 2), ("C:\\one", 1), ("C:\\one;", 2),
    ('"C:\\one space";;C:\\two;C:\\two;', 1), ("%HOME%\\tools;;", 2),
])
def test_append_keeps_every_byte_and_type(value, kind):
    folder = "C:\\app\\bin"
    result = commands.append(value, kind, folder)
    assert result == value + (";" if value else "") + folder
    assert commands.append(result, kind, folder) is None


@pytest.mark.parametrize("entry", [
    "C:\\APP\\BIN", "c:/app/bin/", '"c:\\app\\bin\\"', "%CLI_TEST_HOME%\\bin",
    "%cli_test_home%\\bin\\",
])
def test_existing_case_quotes_slashes_and_variables(entry, monkeypatch):
    monkeypatch.setenv("CLI_TEST_HOME", "C:\\app")
    assert commands.append("C:\\before;" + entry + ";C:\\after;", 2, "c:\\app\\bin") is None


@pytest.mark.parametrize("value,kind", [(3, 1), (["a"], 7), ("a", 4), ("a\0b", 1)])
def test_non_string_types_and_nul_are_refused(value, kind):
    with pytest.raises(ValueError):
        commands.append(value, kind, "C:\\app\\bin")


@pytest.mark.parametrize("value", ["a" * 32760, "\U0001f600" * 16380], ids=["ascii-limit", "utf16-limit"])
def test_environment_limit_is_utf16_and_never_truncates(value):
    with pytest.raises(ValueError, match="too long"):
        commands.append(value, 2, "C:\\app\\bin")


def test_limit_is_not_the_setx_1024_character_limit():
    assert commands.append("a" * 2000, 1, "C:\\app\\bin").startswith("a" * 2000 + ";")


def test_content_uses_own_folder_no_absolute_batch_literals(tmp_path):
    home = tmp_path / 'own ! ^ & café' / "app"
    executable = home.parent / "tools/amplifier-unified/Scripts/python.exe"
    files = commands.scripts(home, executable)
    assert set(files) == commands.NAMES
    assert set(files) == {"amplifier.cmd", "amplifier", "_unified_cli.py"}
    cmd, bash = files["amplifier.cmd"], files["amplifier"]
    assert b'setlocal DisableDelayedExpansion\r\n' in cmd
    assert b'%%~fI' in cmd  # Canonical data path: the private reader refuses "..".
    assert b'"%AMPLIFIER_CLI_HOME%" %*\r\n@exit /b %errorlevel%\r\n' in cmd
    assert b'-I -B "%~dp0_unified_cli.py"' in cmd
    assert b"%~dp0.." in cmd and str(home).encode() not in cmd
    assert b'exec "$bin"/' in bash and b'"$home" "$@"\n' in bash
    assert b"python.exe" in cmd and b"python.exe" in bash
    assert files["_unified_cli.py"] == commands.DISPATCH.encode()


@pytest.mark.parametrize("part", ["bad%name", "bad!name", "bad^name", "bad&name", 'bad"name', "café"])
def test_unsafe_literal_relative_path_is_refused(tmp_path, part):
    with pytest.raises(ValueError):
        commands.scripts(tmp_path / "app", tmp_path / part / "amplifier-unified.exe")


@pytest.mark.parametrize("part", ["bad;name", 'bad"name', "bad\nname", "bad%name"])
def test_unrepresentable_path_entry_is_refused(tmp_path, part):
    with pytest.raises(ValueError):
        commands.scripts(tmp_path / part, tmp_path / "exe")


@pytest.fixture
def model(tmp_path, monkeypatch):
    from amplifier_web import windows_files, windows_uninstall, deployment
    # Import on the real platform before the portable model selects Windows.
    from amplifier_web.app_updates import version_tuple  # noqa: F401
    home = tmp_path / "app"
    home.mkdir()
    state = SimpleNamespace(home=home, value="%TOOLS%\\bin;;C:\\other;",
                            kind=2, writes=[], broadcasts=0, fail=None, conflict=False,
                            external_edit=False, signals=[])
    monkeypatch.setattr(signal, "signal", lambda *args: state.signals.append(args))
    monkeypatch.setattr(commands.sys, "platform", "win32")
    monkeypatch.setattr(commands.sys, "prefix", str(tmp_path / "tools/amplifier-unified"))
    monkeypatch.setattr(windows_files, "address", Path)
    monkeypatch.setattr(windows_uninstall, "named", lambda *a, **kw: nullcontext())
    @contextmanager
    def directory(path, *, owned_root, create=False):
        assert owned_root == home
        if create:
            path.mkdir(parents=True, exist_ok=True)
        elif not path.is_dir():
            raise FileNotFoundError(path)
        def read(name, *, limit):
            raw = (path / name).read_bytes()
            assert len(raw) <= limit
            return raw
        @contextmanager
        def removal(name, expected_sha256):
            raw = read(name, limit=8192)
            if hashlib.sha256(raw).hexdigest() != expected_sha256:
                raise ValueError("Changed private file")
            def remove():
                assert (path / name).read_bytes() == raw
                (path / name).unlink()
            yield remove
        yield SimpleNamespace(read_private=read, removal_private=removal)
    monkeypatch.setattr(windows_files, "directory", directory)
    def write(path, raw, *, owned_root):
        assert owned_root == home
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw.encode() if isinstance(raw, str) else raw)
    monkeypatch.setattr(deployment, "write_private", write)
    @contextmanager
    def environment(*, write=False):
        before = state.value, state.kind
        pending = []
        def commit():
            if state.conflict:
                raise OSError("Concurrent registry edit")
            state.value, state.kind = pending[-1]
            state.writes.append(pending[-1])
        state.pending = pending
        yield state, commit
        if not pending and not state.external_edit:
            assert (state.value, state.kind) == before
    monkeypatch.setattr(commands, "environment", environment)
    monkeypatch.setattr(commands, "_read", lambda handle: (state.value, state.kind))
    def set_value(handle, value, kind):
        if state.fail:
            raise state.fail
        state.pending.append((value, kind))
    monkeypatch.setattr(commands, "_set", set_value)
    def broadcast():
        state.broadcasts += 1
    monkeypatch.setattr(commands, "_broadcast", broadcast)
    state.record = lambda: json.loads((home / "config/services" / commands.RECORD).read_text())
    return state


@pytest.mark.parametrize("before,kind", [(None, 2), ("", 1), ("", 2), ("C:\\a;;C:\\b;", 1)])
def test_once_then_exact_uninstall_restores_absent_empty_text_and_type(model, before, kind):
    model.value, model.kind = before, kind
    commands.ensure(model.home)
    assert model.value == (before + ";" if before else "") + str(model.home / "bin")
    assert model.kind == kind and model.record()["state"] == "added"
    assert model.broadcasts == 1
    commands.ensure(model.home)
    assert len(model.writes) == 1
    commands.remove(model.home)
    assert (model.value, model.kind) == (before, kind)
    assert model.broadcasts == 2
    commands.remove(model.home)
    assert len(model.writes) == 2


@pytest.mark.parametrize("state", ["added", "present"])
def test_manual_removal_is_not_undone_by_setup_or_later_start(model, state):
    if state == "present":
        model.value += ";" + str(model.home / "bin")
    commands.ensure(model.home)
    assert model.record()["state"] == state
    writes = len(model.writes)
    model.value = "C:\\the-person-removed-it;"
    commands.ensure(model.home)
    commands.ensure(model.home, setup=True)
    assert model.value == "C:\\the-person-removed-it;" and len(model.writes) == writes


@pytest.mark.parametrize("before,kind", [(None, 2), ("", 1), ("", 2), ("C:\\a;;C:\\b;", 1)])
def test_setup_readds_after_own_uninstall_but_host_start_does_not(model, before, kind):
    model.value, model.kind = before, kind
    commands.ensure(model.home, setup=True)
    commands.remove(model.home)
    assert (model.value, model.kind) == (before, kind)
    assert model.record()["state"] == "removed" and len(model.writes) == 2
    commands.ensure(model.home)
    assert (model.value, model.kind) == (before, kind) and len(model.writes) == 2
    # A second setup must record its own baseline, not reuse the first addition.
    second_before, second_kind = "C:\\changed;;%TOOLS%\\bin;", 3 - kind
    model.value, model.kind = second_before, second_kind
    commands.ensure(model.home, setup=True)
    row = model.record()
    assert row["state"] == "added" and row["before"] == second_before and row["kind"] == second_kind
    assert model.value == row["after"] == second_before + ";" + str(model.home / "bin")
    commands.ensure(model.home, setup=True)
    commands.ensure(model.home)
    assert len(model.writes) == 3
    commands.remove(model.home)
    assert (model.value, model.kind) == (second_before, second_kind)
    assert model.record()["state"] == "removed" and len(model.writes) == 4


def test_preexisting_entry_is_not_owned_or_removed(model):
    model.value += ";" + str(model.home / "bin")
    earlier = model.value
    commands.ensure(model.home)
    assert model.record()["state"] == "present" and model.writes == []
    commands.remove(model.home)
    assert model.value == earlier and model.writes == []


def test_uninstall_without_a_path_record_stays_silent(model, caplog):
    commands.remove(model.home)
    assert model.writes == [] and not list(model.home.iterdir())
    assert not caplog.records


def test_other_entries_edits_order_and_type_survive_uninstall(model):
    commands.ensure(model.home)
    model.value = 'C:\\new;;' + model.value + ';%ADDED_LATER%\\bin;'
    model.kind = 1
    expected = model.value.replace(";" + str(model.home / "bin") + ";", ";")
    commands.remove(model.home)
    assert model.value == expected and model.kind == 1


def test_duplicates_or_changed_spelling_are_not_deleted(model):
    commands.ensure(model.home)
    model.value += ";" + str(model.home / "bin")
    earlier = model.value
    commands.remove(model.home)
    assert model.value == earlier


@pytest.mark.parametrize("error", [PermissionError("refused"), OSError("full"), RuntimeError("unavailable")])
def test_registry_failure_never_stops_start_and_is_not_replayed(model, error, monkeypatch):
    from amplifier_web import cli, reset, source_store_repair
    model.fail = error
    reached = []
    monkeypatch.setattr(reset, "repair_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(source_store_repair, "at_host_start", lambda *a: None)
    monkeypatch.setattr(cli, "_serve_unlocked", lambda *a, **kw: reached.append(True))
    cli._serve(SimpleNamespace(), model.home, task_runner=object())
    assert reached == [True] and model.writes == [] and model.record()["state"] == "adding"
    model.fail = None
    cli._serve(SimpleNamespace(), model.home, task_runner=object())
    commands.ensure(model.home, setup=True)
    assert reached == [True, True] and model.writes == []


def test_plain_serve_never_adds_a_command_folder_or_path_entry(model, monkeypatch):
    from amplifier_web import cli, reset
    reached = []
    monkeypatch.setattr(reset, "repair_lock", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(cli, "_serve_unlocked", lambda *a, **kw: reached.append(True))
    cli._serve(SimpleNamespace(), model.home)
    assert reached == [True] and model.writes == [] and not list(model.home.iterdir())


def test_commit_conflict_does_not_overwrite_another_writer(model):
    before = model.value
    model.conflict = True
    commands.ensure(model.home)
    assert model.value == before and model.writes == []


@pytest.mark.parametrize("change", ["text", "type"])
def test_registry_reread_after_private_save_preserves_another_writer(model, monkeypatch, change):
    save = commands._save
    expected = (model.value + ";C:\\another-program", model.kind) if change == "text" else (model.value, 1)
    def concurrent_save(home, row):
        save(home, row)
        if row["state"] == "adding":
            model.value, model.kind = expected
            model.external_edit = True
    monkeypatch.setattr(commands, "_save", concurrent_save)
    commands.ensure(model.home)
    assert (model.value, model.kind) == expected and model.writes == []
    assert model.record()["state"] == "files"
    monkeypatch.setattr(commands, "_save", save)
    commands.ensure(model.home)
    assert model.value == expected[0] + ";" + str(model.home / "bin")
    commands.remove(model.home)
    assert (model.value, model.kind) == expected


def test_private_record_failure_precedes_any_path_change(model, monkeypatch):
    monkeypatch.setattr(commands, "_save", lambda *a: (_ for _ in ()).throw(PermissionError()))
    commands.ensure(model.home)
    assert model.writes == []


def test_pending_commit_removed_only_when_full_value_and_type_match(model, monkeypatch):
    save = commands._save
    def fail_after_commit(home, row):
        if row["state"] == "added":
            raise OSError("Interrupted final record")
        save(home, row)
    monkeypatch.setattr(commands, "_save", fail_after_commit)
    before = model.value
    commands.ensure(model.home)
    assert model.record()["state"] == "adding"
    assert model.broadcasts == 1  # A final record failure must not hide the new environment.
    commands.remove(model.home)
    assert model.value == before


def test_pending_commit_with_changed_value_is_not_adopted(model, monkeypatch):
    model.fail = OSError("write refused")
    commands.ensure(model.home)
    model.fail = None
    model.value += ";" + str(model.home / "bin")
    model.value += ";C:\\later"
    earlier = model.value
    commands.remove(model.home)
    assert model.value == earlier


def test_new_generation_and_rollback_change_only_small_files(model, monkeypatch):
    from amplifier_web import application_generations
    commands.ensure(model.home)
    bin_path = model.home / "bin"
    before = {p.name: p.read_bytes() for p in bin_path.iterdir()}
    bootstrap = commands.sys.prefix
    generation = model.home / "updates/a/new/tools/amplifier-unified"
    monkeypatch.setattr(commands.sys, "prefix", str(generation))
    monkeypatch.setattr(application_generations, "active", lambda home: {
        "prefix": generation, "bootstrap": {"prefix": bootstrap}})
    commands.ensure(model.home)
    after = {p.name: p.read_bytes() for p in bin_path.iterdir()}
    assert before == after and len(model.writes) == 1 and set(after) == commands.NAMES
    times = {p.name: p.stat().st_mtime_ns for p in bin_path.iterdir()}
    commands.ensure(model.home)
    assert {p.name: p.stat().st_mtime_ns for p in bin_path.iterdir()} == times
    monkeypatch.setattr(application_generations, "active", lambda home: None)
    monkeypatch.setattr(commands.sys, "prefix", bootstrap)
    commands.ensure(model.home)
    assert {p.name: p.read_bytes() for p in bin_path.iterdir()} == before
    assert len(model.writes) == 1


def test_unexpected_bin_file_never_puts_folder_on_path(model):
    path = model.home / "bin"
    path.mkdir()
    (path / "python.exe").write_bytes(b"not ours")
    commands.ensure(model.home)
    assert model.writes == []
    assert (path / "python.exe").read_bytes() == b"not ours"


def legacy_commands(model):
    """The last shipped command files and their existing PATH record."""
    commands.ensure(model.home)
    folder = model.home / "bin"
    for old, current in commands.LEGACY_NAMES.items():
        (folder / current).rename(folder / old)
    helper = commands.DISPATCH.replace(
        "'-B', '-I', '-c'", "'-I', '-c'"
    ).replace(
        "executable = prefix / 'Scripts/amplifier.exe'\n"
        "if not executable.is_file():\n"
        "    # A retained bootstrap or generation keeps its original installed command.\n"
        "    executable = prefix / 'Scripts/amplifier-unified.exe'\n",
        "executable = prefix / 'Scripts/amplifier-unified.exe'\n")
    assert hashlib.sha256(helper.encode()).hexdigest() == "1afd7ed73f6f83e23ec0dc94e1c2f6f330a6e32d410c4575e1a800bb7a7bd23c"
    (folder / "_unified_cli.py").write_bytes(helper.encode())
    return folder


@pytest.mark.parametrize("opt_out", [False, True])
def test_legacy_authored_names_are_retired_without_readding_an_opted_out_path(model, opt_out):
    folder = legacy_commands(model)
    if opt_out:
        model.value = "C:\\person-removed-command-folder;"
    before, writes, record = model.value, len(model.writes), model.record()
    commands.ensure(model.home, setup=True)
    assert {path.name for path in folder.iterdir()} == commands.NAMES
    assert (folder / "_unified_cli.py").read_bytes() == commands.DISPATCH.encode()
    assert model.record() == record
    assert model.value == before and len(model.writes) == writes


@pytest.mark.parametrize("name", ["amplifier-unified.cmd", "amplifier-unified", "foreign.exe"])
def test_legacy_migration_preserves_changed_or_foreign_files(model, name):
    folder = legacy_commands(model)
    (folder / name).write_bytes(b"person's file")
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    record, path, writes = model.record(), model.value, len(model.writes)
    commands.ensure(model.home, setup=True)
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before
    assert model.record() == record and model.value == path and len(model.writes) == writes


@pytest.mark.parametrize("name", ["amplifier.cmd", "amplifier"])
def test_changed_current_command_is_preserved(model, name):
    commands.ensure(model.home)
    folder = model.home / "bin"
    (folder / name).write_bytes(b"person's file")
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    commands.ensure(model.home, setup=True)
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == before
    assert len(model.writes) == 1


def test_existing_record_continues_refreshing_its_generated_helper(model):
    commands.ensure(model.home)
    helper = model.home / "bin/_unified_cli.py"
    helper.write_bytes(b"an earlier generated helper")
    commands.ensure(model.home)
    assert helper.read_bytes() == commands.DISPATCH.encode()
    assert len(model.writes) == 1


def test_changed_legacy_file_at_private_removal_prevents_migration(model, monkeypatch):
    from amplifier_web import windows_files
    folder = legacy_commands(model)
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    original = windows_files.directory

    @contextmanager
    def directory(path, **options):
        with original(path, **options) as owned:
            removal = owned.removal_private
            @contextmanager
            def changed(name, digest):
                if name == "amplifier-unified":
                    (path / name).write_bytes(b"changed after observation")
                with removal(name, digest) as remove:
                    yield remove
            owned.removal_private = changed
            yield owned

    monkeypatch.setattr(windows_files, "directory", directory)
    commands.ensure(model.home, setup=True)
    assert {path.name: path.read_bytes() for path in folder.iterdir()} == {
        **before, "amplifier-unified": b"changed after observation"}
    assert len(model.writes) == 1


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_other_platforms_change_nothing(model, monkeypatch, platform):
    monkeypatch.setattr(commands.sys, "platform", platform)
    commands.ensure(model.home)
    commands.remove(model.home)
    assert list(model.home.iterdir()) == [] and model.writes == []


def test_doctor_on_and_off_path_is_read_only(model):
    assert commands.doctor(model.home)["ok"] is False
    assert "Environment Variables" in commands.doctor(model.home)["message"]
    commands.ensure(model.home)
    result = commands.doctor(model.home)
    assert result["ok"] is True and "first matching command" in result["message"]
    assert len(model.writes) == 1


def test_expansion_and_combined_path_cannot_cross_environment_limit(monkeypatch):
    # A modeled environment: Windows refuses the oversized key=value itself.
    # The production code only reads it; no real process PATH need change.
    env = dict(os.environ, LONG_CLI_TEST="x" * 32760)
    monkeypatch.setattr(commands.os, "environ", env)
    with pytest.raises(ValueError, match="too long"):
        commands.append("%LONG_CLI_TEST%", 2, "C:\\app\\bin")
    env["PATH"] = "x" * 32760
    with pytest.raises(ValueError, match="too long"):
        commands.append("C:\\a", 1, "C:\\app\\bin")


def test_repeated_variables_are_counted_without_building_an_oversized_value():
    # Expanding this whole string would allocate hundreds of MB.
    assert commands._expanded_length("%X%;" * 8000, {"x": "a" * 32760}) > commands.LIMIT
    assert commands._expanded_length("a%X%b", {"x": "123"}) == len("a123b") + 1


def test_broadcast_cannot_hold_start_while_windows_do_not_answer(monkeypatch):
    import threading
    import time
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    def hung_windows():
        started.set()
        release.wait(10)
        finished.set()
    monkeypatch.setattr(commands, "_setting_changed", hung_windows)
    try:
        begin = time.monotonic()
        commands._broadcast()
        assert time.monotonic() - begin < 2
        assert started.is_set() and not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)


def test_changed_value_with_nul_is_never_rewritten(model):
    commands.ensure(model.home)
    model.value += ";a\0b"
    before = model.value
    commands.remove(model.home)
    assert model.value == before and len(model.writes) == 1


def test_native_fixture_environment_block_stops_at_nul():
    fixture = Path(__file__).parent / "fixtures/windows_start_again_native.py"
    spec = importlib.util.spec_from_file_location("cli_path_native_fixture", fixture)
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    assert native.environment_values("Path=C:\\one;C:\\two\0EMPTY=\0=C:=C:\\\0\0") == {
        "Path": "C:\\one;C:\\two", "EMPTY": ""}


@pytest.mark.parametrize("selection", ["bootstrap", "new", "old", "foreign", "manual-upgrade"])
@pytest.mark.parametrize("entry", ["amplifier.exe", "amplifier-unified.exe"])
def test_dispatch_selects_active_version_at_call_time_and_waits(model, monkeypatch, selection, entry):
    from amplifier_web import application_generations, app_updates
    import subprocess
    bootstrap = model.home / "bootstrap"
    monkeypatch.setattr(commands.sys, "prefix", str(bootstrap))
    target = None if selection == "bootstrap" else {
        "prefix": model.home / ("selected-" + selection),
        "bootstrap": {"prefix": "foreign" if selection == "foreign" else str(bootstrap)},
        "version": "0.0.1" if selection == "manual-upgrade" else "999.0.0"}
    selected = selection in {"new", "old"}
    prefix = target["prefix"] if selected else bootstrap
    (prefix / "Scripts").mkdir(parents=True)
    (prefix / "Scripts" / entry).write_bytes(b"MZ selected entry")
    checked, called = [], []
    monkeypatch.setattr(application_generations, "active", lambda home: target)
    monkeypatch.setattr(application_generations, "bootstrap_identity", lambda prefix: {"prefix": str(bootstrap)})
    monkeypatch.setattr(application_generations, "verify_candidate", lambda value: checked.append(value))
    monkeypatch.setattr(commands.sys, "argv", ["helper", str(model.home), 'space "quotes"', "100% ! ^ &"])
    monkeypatch.setattr(subprocess, "call", lambda argv: called.append(argv) or 17)
    with pytest.raises(SystemExit) as ended:
        exec(commands.DISPATCH, {"__name__": "__main__"})
    assert ended.value.code == 17
    assert checked == ([target] if selected else [])
    assert called == [[str(prefix / "Scripts" / entry), "--data-dir",
                       str(model.home), 'space "quotes"', "100% ! ^ &"]]


def test_dispatch_ignores_console_interrupts_before_waiting_and_keeps_child_status(model, monkeypatch):
    from amplifier_web import application_generations
    import subprocess
    monkeypatch.setattr(application_generations, "active", lambda home: None)
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    monkeypatch.setattr(commands.sys, "argv", ["helper", str(model.home), "serve"])
    def child(argv):
        assert model.signals == [(signal.SIGINT, signal.SIG_IGN), (signal.SIGBREAK, signal.SIG_IGN)]
        return 130
    monkeypatch.setattr(subprocess, "call", child)
    with pytest.raises(SystemExit) as ended:
        exec(commands.DISPATCH, {"__name__": "__main__"})
    assert ended.value.code == 130


def test_dispatch_missing_installed_entry_is_a_failure_without_retry(model, monkeypatch):
    from amplifier_web import application_generations
    import subprocess
    monkeypatch.setattr(application_generations, "active", lambda home: None)
    monkeypatch.setattr(commands.sys, "argv", ["helper", str(model.home), "--help"])
    calls = []
    def missing(argv):
        calls.append(argv)
        raise FileNotFoundError(argv[0])
    monkeypatch.setattr(subprocess, "call", missing)
    with pytest.raises(FileNotFoundError):
        exec(commands.DISPATCH, {"__name__": "__main__"})
    assert len(calls) == 1


def test_design_names_both_registry_guards_without_claiming_all_edits_are_refused():
    design = " ".join((Path(__file__).parents[1] /
                       "docs/design/native-windows-installation.md").read_text(encoding="utf-8").split())
    assert ("A registry transaction makes Amplifier's write fail when another program changes the value "
            "after that write began. Amplifier reads the value again directly before its write and does "
            "not write when it changed.") in design
    assert "Registry transactions refuse a concurrent edit." not in design


def test_native_cleanup_prints_childs_exact_path_restoration_proof(tmp_path, monkeypatch, capsys):
    fixture = Path(__file__).parent / "fixtures/windows_start_again_native.py"
    spec = importlib.util.spec_from_file_location("cli_cleanup_native_fixture", fixture)
    native = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native)
    root = tmp_path / "start-again-test"
    python = root / "tools/amplifier-unified/Scripts/python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "ownership.json").write_text(json.dumps({"root": str(root)}))
    monkeypatch.setattr(native, "evidence", lambda: evidence)
    monkeypatch.setattr(native, "shared", lambda: SimpleNamespace(
        helpers=lambda: SimpleNamespace(canonical_temp=lambda: tmp_path)))
    proof = "PASS: runner user Path restored exactly, including its type or absence\n"
    monkeypatch.setattr(native, "execute", lambda *a, **kw: {"exitCode": 0, "stdout": proof})
    monkeypatch.setattr(native, "remove_tree", lambda path: __import__("shutil").rmtree(path))
    assert native.cleanup()
    assert proof in capsys.readouterr().out


@pytest.mark.parametrize("valid", [True, False])
def test_dispatch_uses_first_launchers_inline_graph_check(model, monkeypatch, valid):
    from amplifier_web import application_generations, app_component_graph
    import subprocess
    bootstrap, called = Path(commands.sys.prefix), []
    target = {"prefix": model.home / "old-reader-selected",
              "bootstrap": {"prefix": str(bootstrap)}, "version": "999.0.0",
              "componentDigest": "good"}
    monkeypatch.setattr(application_generations, "active", lambda home: target)
    monkeypatch.setattr(application_generations, "bootstrap_identity", lambda prefix: {"prefix": str(bootstrap)})
    monkeypatch.delattr(application_generations, "verify_candidate")
    monkeypatch.setattr(app_component_graph, "normalized", lambda data: data)
    monkeypatch.setattr(app_component_graph, "digest", lambda data: "good" if valid else "changed")
    def graph(argv, **options):
        assert options["timeout"] == 30 and options["capture_output"] is True
        return SimpleNamespace(returncode=0, stdout="[]")
    monkeypatch.setattr(subprocess, "run", graph)
    monkeypatch.setattr(subprocess, "call", lambda argv: called.append(argv) or 17)
    monkeypatch.setattr(commands.sys, "argv", ["helper", str(model.home), "--help"])
    with pytest.raises(SystemExit if valid else ValueError):
        exec(commands.DISPATCH, {"__name__": "__main__"})
    assert len(called) == int(valid)
