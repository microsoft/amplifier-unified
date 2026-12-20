"""The native "launcher follows the app" case: what can be checked without Windows.

The case itself runs only on a Windows runner (`windows-launcher-follow.yml`),
as two jobs: the refresh that starts by itself, and the refresh with "Keep
Amplifier up to date" off.
These cases fail on every platform when the workflow could pass with a failed
check, when the fixture reads a name that the product does not have, when
the fixture's reader of the app's saved state does not match the app's writer,
or when the second job sends another request than the bundled page sends.
The last two cases are about the launcher's portable cases themselves: a pull
request must run them, and the job that runs them must stop for a wrong result.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/windows-launcher-follow.yml"
FIXTURE = ROOT / "tests/fixtures/windows_launcher_follow_native.py"
LISTED = ROOT / ".github/workflows/other-test-files.yml"


@pytest.fixture(scope="module")
def fixture():
    spec = importlib.util.spec_from_file_location("launcher_follow_native_fixture", FIXTURE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def job():
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    (name, value), = document["jobs"].items()
    return document, name, value


def test_the_job_fails_when_a_check_fails_or_is_not_reached(fixture):
    document, name, value = job()
    assert name == "windows-launcher-follow" and "continue-on-error" not in json.dumps(document)
    # One job for each case of the fixture, with that case's number of checks. A case that fails
    # does not end the other one.
    rows = value["strategy"]["matrix"]["include"]
    assert len(rows) == len(fixture.CASES) and value["strategy"]["fail-fast"] is False
    assert {row["case"]: row["checks"] for row in rows} == {case: len(names) for case, names in fixture.CASES.items()}
    assert fixture.CASES["follow"] is fixture.CHECKS and len(fixture.CHECKS) == 10
    steps = {step["name"]: step for step in value["steps"] if "name" in step}
    run, = [step for step in steps.values() if "windows_launcher_follow_native.py run" in step.get("run", "")]
    assert "windows_launcher_follow_native.py run --case ${{ matrix.case }}" in run["run"]
    required = steps["Require every check"]
    cleanup, = [step for step in steps.values() if "windows_launcher_follow_native.py cleanup" in step.get("run", "")]
    # The case and the requirement run only after success; the cleanup always.
    assert "if" not in run and "if" not in required and cleanup["if"] == "always()"
    for step in (run, cleanup):
        assert "$LASTEXITCODE -ne 0" in step["run"] and "throw" in step["run"]
    # Every check by number, the whole status, the job's own case, and no check that is not PASS.
    for names in fixture.CASES.values():
        assert [name.split(".")[0] for name in names] == [str(number) for number in range(1, len(names) + 1)]
    assert "$report.checks.Count -ne ${{ matrix.checks }}" in required["run"]
    assert "$report.case -ne '${{ matrix.case }}'" in required["run"]
    assert "$report.status -ne 'PASS'" in required["run"] and "$_.status -ne 'PASS'" in required["run"]
    order = list(steps)
    assert order.index(run["name"]) < order.index(cleanup["name"]) < order.index("Require every check")
    assert sum(step.get("timeout-minutes", 0) for step in value["steps"]) <= value["timeout-minutes"] + 10
    # Two jobs of one run keep their evidence: each has its own name for it.
    upload, = [step for step in value["steps"] if "upload-artifact" in step.get("uses", "")]
    assert upload["if"] == "always()" and upload["with"]["name"] == "windows-launcher-${{ matrix.case }}"


def test_the_report_is_complete_only_after_the_folder_is_removed(fixture):
    source = FIXTURE.read_text(encoding="utf-8")
    run = source[source.index('def run(case="follow"):'):source.index("def uninstall():")]
    cleanup = source[source.index("def cleanup():"):]
    # `run` never says PASS: the last check belongs to the cleanup.
    assert 'status="PASS"' not in run and 'status="PENDING"' in run and 'return report["status"] == "PENDING"' in run
    # Each case ends at one place, and the report is saved for both: the second case returns inside the block.
    assert run.count('report.update(status="PENDING", stage="Folder cleanup pending")') == len(fixture.CASES)
    assert run.index("    finally:") < run.index('save("result.json", report)\n        print(json.dumps(report), flush=True)')
    assert 'report.update(status="PASS", stage="Complete")' in cleanup
    assert 'all(check["status"] == "PASS" for check in report["checks"])' in cleanup
    # The cleanup gives the folder check the name of the report's own case.
    assert 'names = CASES[report["case"]]' in cleanup and 'report["checks"][-1] = {"name": names[-1]' in cleanup
    assert "skip" not in source.lower().replace("skipped", "").replace("no check is\nskipped", "")


def test_the_workflow_starts_for_the_code_that_the_case_runs():
    document, _, _ = job()
    paths = set(document[True]["pull_request"]["paths"])  # YAML reads the key `on` as True.
    assert {".github/workflows/windows-launcher-follow.yml", "tests/fixtures/windows_launcher_follow_native.py",
            "tests/fixtures/windows_launcher_refresh_native.py", "tests/fixtures/windows_start_again_native.py",
            "tests/fixtures/manual_app_handoff_native.py", "amplifier_web/windows_launcher_follow.py",
            "amplifier_web/windows_launcher_refresh.py", "amplifier_web/windows_launcher_task.py",
            "amplifier_web/windows_consumer_shell.py",
            "amplifier_web/windows_service.py", "amplifier_web/update_drain.py",
            # The update owner's loop: when the request starts, and what the page says after it.
            "amplifier_web/updates.py"} <= paths
    assert all((ROOT / path).is_file() for path in paths)


def test_versions_keep_their_order(fixture):
    number = lambda text: tuple(map(int, text.split(".")))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    # The earlier launcher is older than the candidate. The app is built as a
    # version above every release: a host that is behind a release updates itself.
    assert number(fixture.OLD["version"]) < number(project) < number(fixture.BUILT_AS)
    assert len(fixture.OLD["sha256"]) == 64 and len(fixture.OLD["revision"]) == 40
    assert "*" not in fixture.HELPER.strip("*").replace("*--automatic", "")
    from amplifier_web import windows_launcher_refresh as refresher
    # The pattern that finds the helper's processes names the helper's real command.
    assert "windows_launcher_refresh" in refresher.__name__ and '"--automatic"' in Path(refresher.__file__).read_text()


MODULES = {
    "components": "app_component_graph", "generations": "application_generations",
    "recovery": "windows_app_recovery", "consumer": "windows_consumer", "shell": "windows_consumer_shell",
    "windows_installation": "windows_installation",
    "refresher": "windows_launcher_refresh", "task": "windows_launcher_task",
    "windows_service": "windows_service", "runtime": "windows_task_runtime",
    "windows_uninstall": "windows_uninstall",
    # The second case: the owner's browser session, and the launcher's own offer on the page.
    "auth": "auth", "browser_entry": "browser_entry", "offer": "windows_launcher_follow",
}


def test_every_product_name_that_the_fixture_reads_exists():
    # A wrong name fails only on the Windows runner, after 20 minutes. Find it here.
    tree = ast.parse(FIXTURE.read_text(encoding="utf-8"))
    imported = {(alias.asname or alias.name): alias.name for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module == "amplifier_web" for alias in node.names}
    assert {name: imported.get(name) for name in MODULES} == MODULES
    read = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in MODULES:
            read.setdefault(node.value.id, set()).add(node.attr)
    assert set(read) == set(MODULES)
    missing = sorted(f"{MODULES[alias]}.{name}" for alias, names in read.items() for name in names
                     if not hasattr(importlib.import_module("amplifier_web." + MODULES[alias]), name))
    assert missing == []
    for module, name in (("deployment", "write_private"), ("deployment", "load_server_config"),
                         ("installation_health", "status"), ("updates", "process")):
        assert hasattr(importlib.import_module("amplifier_web." + module), name)
    # The two other fixtures, by the names that this one calls.
    for path, names in (("windows_launcher_refresh_native.py", {"helpers", "command", "require_ci"}),
                        ("windows_start_again_native.py", {"uninstall", "kept_folder_question", "remove_tree"}),
                        ("manual_app_handoff_native.py", {"canonical_temp", "token_user_default_owner"})):
        defined = {node.name for node in ast.parse((ROOT / "tests/fixtures" / path).read_text(encoding="utf-8")).body
                   if isinstance(node, ast.FunctionDef)}
        assert names <= defined, path
    # The release tool's functions that make the app's version commit and its source record.
    import inspect
    spec = importlib.util.spec_from_file_location("launcher_follow_release_names", ROOT / "scripts/release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    assert list(inspect.signature(release.replace_version).parameters) == ["text", "field", "old", "new"]
    assert list(inspect.signature(release.stage_source).parameters) == ["root", "repository", "revision", "version"]
    assert list(inspect.signature(release.version_at).parameters)[0] == "root"
    project = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = tomllib.loads(project)["project"]["version"]
    assert release.version_at(ROOT) == version
    assert tomllib.loads(release.replace_version(project, "version", version, "0.999.0"))["project"]["version"] == "0.999.0"


def test_no_function_of_the_fixture_hides_a_name_of_its_module():
    """A name that a function assigns is that function's own name in its whole body.

    The first run of the second case ended in its check 3: a variable `saved`
    of the first case's check 6 hid a module function `saved` for every helper
    inside `run`. Python says so only when the line runs, and that line runs
    only on the Windows runner, after several minutes. Find it here.
    """
    import symtable
    source = FIXTURE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    top = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)} | {
        target.id for node in tree.body if isinstance(node, ast.Assign)
        for target in node.targets if isinstance(target, ast.Name)}
    assert {"saved_part", "saved_updates", "read", "save", "calls", "CASES"} <= top
    hidden = []

    def walk(table, path):
        here = path + [table.get_name()]
        if table.get_type() == "function":
            hidden.extend("/".join(here) + ": " + symbol.get_name() for symbol in table.get_symbols()
                          if symbol.is_local() and symbol.get_name() in top)
        for child in table.get_children():
            walk(child, here)

    for child in symtable.symtable(source, str(FIXTURE), "exec").get_children():
        walk(child, [])
    assert hidden == []


def test_the_fixture_reads_the_update_state_that_the_app_saves(fixture, tmp_path):
    from amplifier_web import state_records
    database = sqlite3.connect(tmp_path / "app.sqlite3")
    database.execute("CREATE TABLE state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    state_records.initialize(database)
    base = {"revision": 1, "updates": {"phase": "idle"}}
    database.execute("INSERT INTO state VALUES (1, ?)", (json.dumps(base),))
    database.commit()
    assert fixture.saved_updates(tmp_path) == {"phase": "idle"}
    follow = {"phase": "failed", "launcher": {"version": "0.105.0"},
              "attempt": {"id": "a" * 32, "result": "rolled-back"}}
    state = {"revision": 2, "updates": {"phase": "idle", "launcherRefresh": follow}}
    state_records.save(database, state, {}, [], global_keys=["updates"])
    database.commit()
    assert fixture.saved_updates(tmp_path) == state["updates"]
    assert state_records.load(database)["updates"] == fixture.saved_updates(tmp_path)
    assert fixture.app_state(tmp_path)["launcherRefresh"] == follow
    state.pop("updates")
    state_records.save(database, state, {}, [], global_keys=["updates"])
    database.commit()
    assert fixture.saved_updates(tmp_path) == {}
    # The second case reads the update switches from the same store.
    assert fixture.saved_part(tmp_path, "settings") == {}
    state["settings"] = {"updates": {"autoCheck": True, "autoInstall": False, "intervalHours": 4}}
    state_records.save(database, state, {}, [], global_keys=["settings"])
    database.commit()
    assert fixture.saved_part(tmp_path, "settings") == state["settings"] == state_records.load(database)["settings"]
    database.close()
    assert "errorType" in fixture.app_state(tmp_path / "absent")


def test_the_setting_case_sends_the_requests_that_the_bundled_page_sends():
    """The second native case signs in as a browser and sends two requests. They are the page's own.

    The switch "Keep Amplifier up to date" and the install button of the Updates
    section, as the bundled page sends them. When the page sends another
    request, the native case shows nothing about the page any more.
    """
    import amplifier_web
    assets = sorted((Path(amplifier_web.__file__).parent / "static/assets").glob("app-*.js"),
                    key=lambda path: path.stat().st_size)
    assert assets, "The bundled page is not built."
    script = assets[-1].read_text(encoding="utf-8")
    changed = ("The bundled page sends this request in another way now. Read the new form, and change the "
               "request of the native case (page_request in the fixture) together with this case.")
    # The switch, turned off: only `autoInstall: false`, as a patch of the update settings.
    inline_switch = re.search(
        r'onChange:([\w$]+)=>([\w$]+)\(\1\.target\.checked\?\{autoCheck:!0,autoInstall:!0\}:'
        r'\{autoInstall:!1\}\)\}\),"Keep Amplifier up to date"', script)
    if inline_switch:
        switch_end, patcher = inline_switch.start(), inline_switch.group(2)
    else:
        helper_switch = re.search(
            r'onChange:([\w$]+)=>([\w$]+)\(\1\.target\.checked\)\}\),"Keep Amplifier up to date"', script)
        assert helper_switch, changed
        helper_defs = list(re.finditer(
            r'function ' + re.escape(helper_switch.group(2))
            + r'\(([\w$]+)\)\{([\w$]+)\(\1\?\{autoCheck:!0,autoInstall:!0\}:\{autoInstall:!1\}\)',
            script[:helper_switch.start()]))
        assert helper_defs, changed
        switch_end, patcher = helper_defs[-1].start(), helper_defs[-1].group(2)
    assert re.search(r'(?<![\w$])' + re.escape(patcher)
                     + r'=([\w$]+)=>[\w$]+\("settings\.update",\{patch:\{updates:\1\}\}\)',
                     script[:switch_end]), changed
    # The install button: the action alone, with no argument. The host reads a request
    # with no arguments as one with empty arguments, which is what the native case sends.
    inline_install = re.search(r'"data-action":"updates\.install",onClick:\(\)=>[\w$]+\("updates\.install"\)', script)
    if not inline_install:
        helper_install = re.search(r'"data-action":"updates\.install",onClick:([\w$]+)', script)
        assert helper_install, changed
        matches = list(re.finditer(
            r'function ' + re.escape(helper_install.group(1)) + r'\(\)\{', script[:helper_install.start()]))
        assert matches, changed
        match = matches[-1]
        depth, end = 1, match.end()
        while end < len(script) and depth:
            depth += (script[end] == "{") - (script[end] == "}")
            end += 1
        assert depth == 0 and re.search(r'[\w$]+\("updates\.install"\)', script[match.end():end - 1]), changed
    assert 'payload.get("args", {})' in (Path(amplifier_web.__file__).parent / "server.py").read_text(encoding="utf-8")
    source = FIXTURE.read_text(encoding="utf-8")
    assert 'page_request("settings.update", {"patch": {"updates": {"autoInstall": False}}})' in source
    assert 'page_request("updates.install", {})' in source and source.count("page_request(") == 3
    # The action goes with the session cookie of a redeemed ticket, never with the control credential.
    request = source[source.index("def page_request(action, args):"):source.index("def settle(what):")]
    assert "Authorization" not in request and "control_token" not in request
    assert "browser_entry.owner_browser_url(home, config)" in request and "browser_entry.REDEEM_PATH" in request
    assert 'headers = {"Origin": origin, "Cookie": f"{auth.SESSION_COOKIE}={session}"}' in request


def test_the_stand_in_for_uv_is_put_in_place_and_taken_away(fixture, tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "uv-stand-in.exe").write_bytes(b"stand-in")
    monkeypatch.setattr(fixture, "evidence", lambda: evidence)
    (tmp_path / "uv").mkdir()
    program = tmp_path / "uv/uv.exe"
    program.write_bytes(b"real")
    fixture.use_uv(tmp_path, None)
    assert program.read_bytes() == b"real" and fixture.calls(tmp_path) == []
    for mode in ("fail", "hang"):
        fixture.use_uv(tmp_path, mode)
        assert program.read_bytes() == b"stand-in" and (tmp_path / "uv/uv-real.exe").read_bytes() == b"real"
        assert (tmp_path / "uv/fixture-mode.txt").read_text() == mode
    (tmp_path / "uv/fixture-calls.txt").write_text("fail\nhang\n")
    fixture.use_uv(tmp_path, None)
    assert program.read_bytes() == b"real" and not (tmp_path / "uv/uv-real.exe").exists()
    assert fixture.calls(tmp_path) == ["fail", "hang"]
    # The stand-in refuses or waits only for a tool installation into the launcher's folder.
    assert 'args[0] != "tool" || args[1] != "install"' in fixture.STAND_IN
    assert 'GetEnvironmentVariable("UV_TOOL_DIR")' in fixture.STAND_IN and 'Path.Combine(folder, "..", "tools")' in fixture.STAND_IN
    assert "uv-real.exe" in fixture.STAND_IN and "TrimEnd(separators)" in fixture.STAND_IN


# Test files that the listed files import and that `other-test-files.yml` does not run, each with
# the workflow whose pytest command runs it.
ELSEWHERE = {"tests/test_service.py": "coordination.yml",
             "tests/test_context_continuity.py": "coordination.yml",
             "tests/test_task_continuity.py": "coordination.yml",
             "tests/test_windows_service.py": "platform-mechanisms.yml"}


def starts_pytest(line, name):
    """A line of a step that starts pytest with this file: `uv run ... pytest` or `<python> ... -m pytest`.

    Only the plain form counts: the line is one command, it starts with that command, and
    no quotation, variable or comment stands before the file. A second command, a pipe, a
    redirection, a command in the background or a quoted text can hold the words and run
    nothing, or lose the result.
    So a line with another form is no run, and the case fails for it. One line is read at a
    time: a text of several lines that only holds the command is not told from a command.
    Not read: an option after the file that selects none of its cases (`-k`, `-m`).
    """
    words = line.split()
    if name not in words or re.search("[;&|`<>]", line):
        return False
    if any(mark in word for word in words[:words.index(name)] for mark in "\"'#$"):
        return False
    return _starts_pytest(words, name)


def _starts_pytest(words, name):
    if "pytest" not in words:
        return False
    before, after = words[:words.index("pytest")], words[words.index("pytest"):]
    # `uv run` and then only options. Then `pytest`, or a Python with only options and `-m` last.
    wrapper = before[:2] == ["uv", "run"]
    if wrapper:
        before = list(itertools.dropwhile(lambda word: word.startswith("-"), before[2:]))
    python = (len(before) > 1 and "python" in before[0].lower() and before[-1] == "-m"
              and all(word.startswith("-") for word in before[1:]))
    if not (wrapper and not before or python):
        return False
    # A collection only runs no case.
    if {"--collect-only", "--co"} & set(after):
        return False
    # The file is an argument, not the value of an option. So the word before it is `pytest`,
    # another argument, an option that holds its value (`--tb=short`), or a known option with no value.
    def argument(index):
        last = after[index - 1]
        return not last.startswith("-") or "=" in last or last in ("-q", "-ra", "-s", "-x", "-v")
    return any(word == name and argument(index) for index, word in enumerate(after))


def command_lines(run):
    """The lines of a step's text. A line that continues on the next one is joined to it."""
    return re.sub(r"[\\`][ \t]*\n", " ", run).splitlines()


@pytest.mark.parametrize("text,runs", [
    ("uv run --no-sync pytest -q tests/test_one.py", True),
    (".\\.native-test-venv\\Scripts\\python.exe -B -m pytest -q -ra tests/test_one.py", True),
    ("uv run --no-sync python -m pytest tests/test_one.py", True),
    ("uv run --no-sync pytest -q \\\n  tests/test_one.py", True),
    ("python -m pytest -q `\n  tests/test_one.py", True),
    ("uv run echo pytest tests/test_one.py", False),
    ("echo pytest tests/test_one.py", False),
    ("# uv run pytest tests/test_one.py", False),
    ("uv run pytest tests/test_two.py # tests/test_one.py", False),
    ("uv run pytest --ignore tests/test_one.py", False),
    ("uv run pytest --ignore-glob tests/test_one.py", False),
    ("uv run pytest tests/test_one.py || true", False),
    ("uv run pytest --collect-only tests/test_one.py", False),
    ("uv run pytest tests/test_one.py::test_x", False),
    ("uv run pytest tests/test_two.py\necho tests/test_one.py", False),
    ("uv run pytest tests/test_two.py; echo tests/test_one.py", False),
    ("uv run pytest tests/test_two.py && echo tests/test_one.py", False),
    ("uv run pytest tests/test_one.py | tee log", False),
    ("echo start; uv run pytest tests/test_one.py; echo done", False),
    ("uv run pytest tests/test_two.py && uv run pytest tests/test_one.py", False),
    ("uv run pytest tests/test_one.py & wait", False),
    ('echo "note; uv run pytest tests/test_one.py ; end"', False),
    ('echo "uv run pytest tests/test_one.py"', False),
    ('uv run pytest -k "x tests/test_one.py y"', False),
    ("uv run pytest -k 'x tests/test_one.py y' tests/test_two.py", False),
    ("uv run pytest tests/test_one.py --collect-only", False),
    ("uv run pytest tests/test_one.py # a note; with a mark", False),
    ("x=$(uv run pytest tests/test_one.py)", False),
    ("if uv run pytest tests/test_one.py", False),
    ("uv run pytest tests/test_two.py > tests/test_one.py", False),
    ("uv run pytest tests/test_two.py 2> tests/test_one.py", False),
    ("uv run pytest < tests/test_one.py", False),
    ("uv run pytest $OPTIONS tests/test_one.py", False),
    ("uv run pytest -k tests/test_one.py", False),
    ("uv run pytest -c tests/test_one.py tests/test_two.py", False),
    ("uv run pytest --deselect tests/test_one.py", False),
    ("uv run pytest --junitxml tests/test_one.py", False),
    ("uv run pytest -p no:cacheprovider tests/test_one.py", True),
    ("uv run pytest -q -ra --tb=short tests/test_two.py tests/test_one.py", True),
    ('python -m pytest -q tests/test_one.py -k "not slow"', True),
    ("uv run pytest tests/test_one.py # a note", True),
])
def test_a_line_that_starts_pytest_with_a_file_is_told_from_a_line_that_has_the_words(text, runs):
    assert any(starts_pytest(line, "tests/test_one.py") for line in command_lines(text)) == runs


def given_to_pytest(program):
    """The files and the single cases that the step's program gives pytest: its `FILES` and `CASES`.

    Also the names that its `NOT_ON_WINDOWS` leaves out. A file name anywhere else in the program is no run.
    """
    values = {node.targets[0].id: node.value for node in ast.parse(program).body
              if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}
    files = values["FILES"].func.value.value.split()  # A text with one file in each line, and `.split()`.
    cases = ast.literal_eval(values["CASES"])
    left_out = [key.value for key in values["NOT_ON_WINDOWS"].keys]
    assert files and len(set(files)) == len(files) and all("::" in case for case in cases)
    # The program gives pytest exactly these, less what this runner leaves out.
    assert "files = [file for file in [*FILES, *CASES] if file not in left_out]" in program
    assert '*files, *(f"--deselect={name}" for name in left_out if "::" in name)]).returncode' in program
    return files, cases, left_out


def test_a_pull_request_runs_every_launcher_case_file():
    """A name in a path filter starts a workflow. Only a pytest command runs a file.

    Until `other-test-files.yml` no pull-request check ran the launcher's
    portable cases, and nobody saw that. A new `tests/test_windows_launcher_*.py`
    fails here until that workflow starts for it and runs it. The same holds for
    every file that the workflow lists: what it runs, and what those files read,
    starts it.
    """
    document = yaml.safe_load(LISTED.read_text(encoding="utf-8"))
    assert not [word for word in ("continue-on-error", "working-directory", '"defaults"') if word in json.dumps(document)]
    triggers = document[True]  # YAML reads the key `on` as True.
    paths = triggers["pull_request"]["paths"]
    assert triggers["push"] == {"branches": ["main"], "paths": paths} and "workflow_dispatch" in triggers
    # A new push to a pull request ends only that pull request's earlier run. A run by hand and a run
    # for a push to main are for the same commit; the event's name keeps them in two groups.
    assert document["concurrency"] == {
        "group": "other-test-files-${{ github.event_name }}-${{ github.event.pull_request.number || github.sha }}",
        "cancel-in-progress": True}
    (job,) = document["jobs"].values()
    assert job["strategy"]["matrix"] == {"os": ["ubuntu-latest", "windows-latest"]} and "if" not in job
    (step,) = [step for step in job["steps"] if "pytest" in step.get("run", "")]
    assert step == job["steps"][-1] and "if" not in step
    # The step ends with a failure for a failed case, an unexpected skip and a file with no passed case.
    for refusal in ('problems.append(f"failed: {name}")', "does not expect that on this runner",
                    "no case of this file passed", "this step expects a failure, and no case had it", "sys.exit(1)"):
        assert refusal in step["run"]
    files, cases, left_out = given_to_pytest(step["run"])
    run = sorted({*files, *(case.split("::")[0] for case in cases)})
    # The Windows job can leave out a listed file, or a case of one, by name. The two
    # files with cases that need Windows are never left out there as a whole.
    assert [name for name in left_out if name.split("::")[0] not in run] == []
    for kept in ("tests/test_browser_entry.py", "tests/test_windows_bootstrap_prototype.py"):
        assert kept in files and kept not in left_out

    def starts(path):
        return any(re.fullmatch(re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*"), path)
                   for pattern in paths)

    launcher = sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").glob("test_windows_launcher_*.py"))
    assert Path(__file__).resolve().relative_to(ROOT).as_posix() in launcher and len(launcher) >= 5
    assert [name for name in launcher if name not in files] == []
    assert [name for name in run if not (ROOT / name).is_file() or not starts(name)] == []
    # A launcher test file that does not exist yet starts the workflow too, and this case then fails for it.
    assert starts("tests/test_windows_launcher_a_name_that_no_file_has.py")
    # These tests exercise host imports and installed dependencies, so every
    # app file and the lock start the workflow, alongside the fixture inputs.
    for needed in ("amplifier_web/windows_consumer.py", "amplifier_web/host/config.py", "uv.lock", "pyproject.toml",
                   "scripts/release.py",
                   WORKFLOW.relative_to(ROOT).as_posix(), FIXTURE.relative_to(ROOT).as_posix(),
                   *(f".github/workflows/{name}" for name in set(ELSEWHERE.values())),
                   "tests/fixtures/windows_launcher_refresh_native.py", "tests/fixtures/windows_start_again_native.py",
                   "tests/fixtures/manual_app_handoff_native.py", "tests/conftest.py"):
        assert (ROOT / needed).is_file() and starts(needed), needed
    # Every test file that a listed file imports, directly or through another one.
    reached, queue = set(), list(run)
    while queue:
        name = queue.pop()
        if name not in reached:
            reached.add(name)
            for node in ast.walk(ast.parse((ROOT / name).read_text(encoding="utf-8"))):
                modules = ([node.module] if isinstance(node, ast.ImportFrom) and node.module
                           else [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
                queue += [f"tests/{module}.py" for module in modules if (ROOT / f"tests/{module}.py").is_file()]
    assert [name for name in sorted(reached) if not starts(name)] == []
    # And the other way: the step runs every test file that the path filter names. A name below
    # `paths:` that nothing runs is the gap that this workflow closes. The only others are test
    # files that a run file imports. An import runs none of their cases, so each has a line that
    # starts pytest with it, in a step enabled on PRs and no folder of its own whose failure
    # fails its job, in another workflow that starts for a pull request (a step in another
    # folder runs another file of that name). Not read here: the condition of that step's job,
    # whether that workflow starts for a change of the file alone, and what the step's other
    # lines do with the command's result (a step in PowerShell ends with the status of its last
    # command, so a line after the command must check it; a shell can be told to go on after a
    # failure). A command form that this case does not know fails it; that does not say that
    # the file is not run.
    named = [path for path in paths if path.startswith("tests/test_") and "*" not in path]
    assert sorted(set(named) - set(run)) == sorted(ELSEWHERE)
    for name, workflow in ELSEWHERE.items():
        assert name in reached, name
        other = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))
        assert "pull_request" in other[True], workflow
        def enabled_on_pr(step):
            if "if" not in step:
                return True
            # Only this exact manual-only exclusion is known to leave PRs on
            # the unchanged ordinary route. No other conditional is accepted.
            if workflow != "platform-mechanisms.yml" or step["if"] != "${{ !inputs.reset_adapters_only }}":
                return False
            selection = other[True]["workflow_dispatch"]["inputs"]["reset_adapters_only"]
            return selection["type"] == "boolean" and selection["default"] is False
        assert [job for job, body in other["jobs"].items() for step in body.get("steps", [])
                if enabled_on_pr(step) and not step.get("continue-on-error") and not body.get("continue-on-error")
                and "working-directory" not in step and "defaults" not in body and "defaults" not in other
                and any(starts_pytest(line, name) for line in command_lines(step.get("run", "")))
                ], (name, workflow)
    assert [path for path in paths if "*" not in path and not (ROOT / path).is_file()] == []


NEEDS_WINDOWS = "import pytest\n@pytest.mark.skip(reason='native prototype PowerShell model pending')\ndef test_one(): pass\n"


ONE_FAILS = "def test_one(): assert False\ndef test_two(): pass\n"
BY_NAME = "def test_one(): pass\n# The step gives pytest this case by its name, not the whole file.\n"
SIBLING = "def test_one(): pass\ndef test_two(): pass\n# The step gives pytest only the second case, by its name.\n"
EXPECTED_ON_WINDOWS = "import pytest\n@pytest.mark.xfail(strict=True)\ndef test_one(): assert False\ndef test_two(): pass\n"


@pytest.mark.parametrize("body,windows,stops", [
    ("def test_one(): pass\n", False, None),
    # What the Windows job leaves out by name, Linux runs.
    (ONE_FAILS, True, None),
    (ONE_FAILS, False, "failed: tests/test_one.py::test_one"),
    ("def test_one(): assert False\n", False, "failed: tests/test_one.py::test_one"),
    ("import nothing_with_this_name\n", False, "no case of this file passed: tests/test_one.py"),
    ("import pytest\n@pytest.mark.skip(reason='another reason')\ndef test_one(): pass\ndef test_two(): pass\n",
     False, "skipped, and this step does not expect that on this runner: tests/test_one.py::test_one: another reason"),
    # A case that needs Windows may be skipped on Linux and never on Windows.
    (NEEDS_WINDOWS + "def test_two(): pass\n", False, None),
    (NEEDS_WINDOWS + "def test_two(): pass\n", True, "skipped, and this step does not expect that on this runner"),
    (NEEDS_WINDOWS, False, "no case of this file passed: tests/test_one.py"),
    # An expected failure that the step's list names only for Windows: Windows may have it, Linux not.
    (EXPECTED_ON_WINDOWS, True, None),
    (EXPECTED_ON_WINDOWS, False, "expected to fail, and this step does not expect that: tests/test_one.py::test_one"),
    # An expected failure that the list does not name.
    (EXPECTED_ON_WINDOWS.replace("test_one", "test_other"), True,
     "expected to fail, and this step does not expect that: tests/test_one.py::test_other"),
    # The list names an expected failure for this runner, and the case has none: the list is behind.
    ("def test_one(): pass\n", True, "this step expects a failure, and no case had it: tests/test_one.py::test_one"),
    (BY_NAME, True, "this step expects a failure, and no case had it: tests/test_one.py::test_one"),
    # pytest did not get the case with the expected failure, only another case of its file.
    (SIBLING, True, None),
])
def test_the_step_that_runs_the_listed_files_stops_for_a_wrong_result(tmp_path, monkeypatch, body, windows, stops):
    """The step's own program, with one made-up test file in place of its list."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    project = tmp_path / "test_ancestor/project"
    project.mkdir(parents=True)
    monkeypatch.setenv("PYTEST_ADDOPTS", f"--rootdir={tmp_path} --deselect=tests/test_one.py::test_two")
    done, cases = listed_step(project, body, windows)
    # Assert raw producer identities too: a prefixed name must not be repaired
    # or excused by the workflow's exact allowlist matching.
    assert {case.get("classname") for case in cases if case.get("classname")} <= {"tests.test_one"}
    assert "tests/test_one.py: " in done.stdout, done.stdout + done.stderr
    assert ("left out on this runner: tests/test_one.py::test_one: a reason" in done.stdout) == (body == ONE_FAILS and windows)
    if stops is None:
        assert done.returncode == 0 and "stop the job" not in done.stdout, done.stdout + done.stderr
    else:
        assert done.returncode == 1 and stops in done.stdout, done.stdout + done.stderr


def listed_step(tmp_path, body, windows, *, local_config=True):
    """Run the unchanged workflow decision program in its synthetic repository."""
    document = yaml.safe_load(LISTED.read_text(encoding="utf-8"))
    (job,) = document["jobs"].values()
    program = job["steps"][-1]["run"]
    leave = 'NOT_ON_WINDOWS = {"tests/test_one.py::test_one": "a reason"}' if body == ONE_FAILS else "NOT_ON_WINDOWS = {}"
    given = (('FILES = []', 'CASES = ["tests/test_one.py::test_one"]') if body == BY_NAME else
             ('FILES = []', 'CASES = ["tests/test_one.py::test_two"]') if body == SIBLING else
             ('FILES = ["tests/test_one.py"]', "CASES = []"))
    for pattern, replacement in ((r'FILES = """.*?"""\.split\(\)', given[0]),
                                 (r"CASES = \[[^\]]*\]", given[1]),
                                 # Replace appended selections too: this repository has only test_one.py.
                                 (r'CASES\.extend\("tests/test_windows_consumer_adoption\.py::" \+ name for name in \(.*?\)\)', "pass"),
                                 (r'CASES\.append\(\s*"tests/test_windows_launcher_refresh_prestop\.py::"\s*"test_native_windows_directory_identity_rename_and_extended_discard"\s*\)', "pass"),
                                 (r'CASES\.extend\("tests/test_consumer_bootstrap_packaging\.py::" \+ name for name in \(.*?\)\)', "pass"),
                                 (r"NOT_ON_WINDOWS = \{.*?\n\}", leave),
                                 (r"EXPECTED_FAILURES = \{.*?\n\}", 'EXPECTED_FAILURES = {"tests/test_one.py::test_one": windows}'),
                                 (r'windows = sys\.platform == "win32"', f"windows = {windows}"),
                                 # The job requires CI's Python. This case is about the step's decisions.
                                 (r"assert sys\.version_info\[:2\] == \(3, 13\), sys\.version", "pass")):
        program, count = re.subn(pattern, lambda match: replacement, program, flags=re.S)
        assert count == 1, pattern
    (tmp_path / "tests/fixtures").mkdir(parents=True)
    (tmp_path / "tests/test_one.py").write_text(body, encoding="utf-8")
    if local_config:
        # cwd alone does not stop pytest from discovering an ancestor config.
        (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    # On Windows the step takes the account as the owner of new folders from this file.
    helpers = "tests/fixtures/manual_app_handoff_native.py"
    assert helpers in program
    (tmp_path / helpers).write_bytes((ROOT / helpers).read_bytes())
    (tmp_path / "step.py").write_text(program, encoding="utf-8")
    done = subprocess.run([sys.executable, "-B", str(tmp_path / "step.py")], cwd=tmp_path, capture_output=True, text=True,
                          timeout=120, env={**os.environ, "RUNNER_TEMP": str(tmp_path), "PYTEST_ADDOPTS": ""})
    cases = list(ET.parse(tmp_path / "listed-test-files.xml").iter("testcase"))
    return done, cases


def test_synthetic_workflow_without_local_config_rejects_ancestor_prefixed_case(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    project = tmp_path / "test_ancestor/project"
    project.mkdir(parents=True)
    done, cases = listed_step(project, "def test_one(): pass\n", False, local_config=False)
    case, = cases
    assert case.get("classname") == "test_ancestor.project.tests.test_one"
    assert not list(case)  # The test passed; the workflow must reject the wrong identity.
    assert done.returncode == 1
    assert "no case of this file passed: tests/test_one.py" in done.stdout

