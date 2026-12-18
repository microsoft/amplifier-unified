"""Regression tests preventing Python bytecode writes into sealed consumer bundles."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
PTH_SOURCE = ROOT / "amplifier_web" / "_amplifier_no_bytecode.pth"


def _create_venv(path: Path) -> tuple[Path, Path]:
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(path)], check=True)
    site_packages = (
        path / "Lib" / "site-packages"
        if os.name == "nt"
        else next(path.glob("lib/python*/site-packages"))
    )
    python = path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return python, site_packages


@pytest.mark.parametrize("flags", [[], ["-I"], ["-s"], ["-E"], ["-I", "-s"]])
def test_sealed_bundle_pth_disables_bytecode_without_env_or_B(tmp_path: Path, flags: list[str]):
    """Inside a sealed bundle (bundle.json next to prefix), .pth suppresses bytecode even under -I."""
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "bundle.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    python, site_packages = _create_venv(payload / "python")
    (site_packages / "_amplifier_no_bytecode.pth").write_bytes(PTH_SOURCE.read_bytes())
    (site_packages / "probe_target.py").write_text("VALUE = 123\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    result = subprocess.run(
        [str(python), *flags, "-c", "import sys, probe_target; print(sys.dont_write_bytecode, probe_target.VALUE)"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.strip() == "True 123"
    assert list(site_packages.rglob("*.pyc")) == []


def test_sealed_bundle_pth_is_noop_in_regular_venv(tmp_path: Path):
    """Outside a sealed bundle (no bundle.json next to prefix), dev venv bytecode policy is untouched."""
    python, site_packages = _create_venv(tmp_path / "dev-venv")
    (site_packages / "_amplifier_no_bytecode.pth").write_bytes(PTH_SOURCE.read_bytes())

    env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
    result = subprocess.run(
        [str(python), "-c", "import sys; print(sys.dont_write_bytecode)"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert result.stdout.strip() == "False"


def test_wheel_packages_pth_at_site_packages_root_and_passes_consumer_composition(tmp_path: Path):
    """Built universal wheel ships _amplifier_no_bytecode.pth at wheel root and passes package/verify."""
    from hatchling.build import build_wheel
    from amplifier_web import __version__, consumer_composition as composition

    release_source = ROOT / "amplifier_web" / "release-source.json"
    had_release_source = release_source.exists()
    original_bytes = release_source.read_bytes() if had_release_source else None
    revision = "a" * 40
    try:
        if not had_release_source:
            release_source.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "repository": "microsoft/amplifier-unified",
                        "version": __version__,
                        "revision": revision,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        else:
            revision = json.loads(original_bytes)["revision"]

        wheel_name = build_wheel(str(tmp_path))
        wheel = tmp_path / wheel_name
        with zipfile.ZipFile(wheel) as archive:
            names = set(archive.namelist())
            assert "_amplifier_no_bytecode.pth" in names
            assert "amplifier_web/_amplifier_no_bytecode.pth" not in names
            assert archive.read("_amplifier_no_bytecode.pth") == PTH_SOURCE.read_bytes()

        app_zip = tmp_path / f"amplifier-application-{__version__}.zip"
        descriptor = composition.package_application(wheel, app_zip, version=__version__, revision=revision)
        assert any(row["path"] == "_amplifier_no_bytecode.pth" for row in descriptor["files"])
        composition.verify_application(wheel, app_zip, version=__version__, revision=revision)
    finally:
        if not had_release_source and release_source.exists():
            release_source.unlink()


def test_worker_commands_include_no_bytecode_flag(tmp_path: Path):
    """Internal worker subprocess commands pass -B so they never write .pyc even before site.py."""
    from amplifier_web.history_projection_process import ProcessProjector

    projector = ProcessProjector(tmp_path)
    assert "-B" in projector._command

    for rel_path, expected in [
        ("amplifier_web/shell_query_owner.py", "(sys.executable, '-B', '-s', '-m', 'amplifier_web.shell_query_worker')"),
        ("amplifier_web/automatic_naming_query.py", "(sys.executable, '-B', '-s', '-m', 'amplifier_web.shell_query_worker')"),
        ("amplifier_web/work_windows.py", "(sys.executable, '-B', '-s', '-m', 'amplifier_web.event_window_worker')"),
        ("amplifier_web/update_retention.py", "sys.executable, '-B', '-m', __name__, operation,"),
    ]:
        text = (ROOT / rel_path).read_text(encoding="utf-8")
        assert expected in text, f"Missing -B in {rel_path}"


def test_isolated_python_subprocesses_in_package_also_pass_B():
    """Every -I invocation of a local Python interpreter in amplifier_web/ must pair with -B.

    Python's -I flag ignores PYTHONDONTWRITEBYTECODE=1; omitting -B lets probes
    and helpers write __pycache__/*.pyc into sealed consumer bundles.
    """
    # Lines that intentionally check external binaries or remote host commands,
    # or explicitly preserve conditional -B for non-packaged legacy test contracts.
    allowed_lines = {
        "amplifier_web/consumer_online_setup.py": {"/usr/bin/amplifier-desktop"},
        "amplifier_web/test_job_transport.py": {"['python3', '-I', '-c'"},
        "amplifier_web/test_environment_setup.py": {"amplifier_bundle_digital_twin_universe"},
        "amplifier_web/terminal_install_client.py": {"COMMAND_SOURCE"},
        # Conditional -B sites that already pass -B whenever running in a consumer bundle:
        "amplifier_web/app_replacement.py": {"if target['qualification'].get('consumerBundle')"},
        "amplifier_web/update_readiness.py": {"if packaged is not None"},
        "amplifier_web/windows_consumer_shell.py": {"host/python"},
        "amplifier_web/app_updates.py": {"if consumer is not None", "if previous_runtime is not None"},
        "amplifier_web/windows_service.py": {"if packaged else"},
        "amplifier_web/application_generations.py": {"if consumer else", "if packaged else"},
        "amplifier_web/decision_accounts.py": {"if sys.dont_write_bytecode else"},
    }
    flag_i = re.compile(r"""['"]-I['"]""")
    flag_b = re.compile(r"""['"]-B['"]""")
    offenders: list[str] = []
    for path in sorted((ROOT / "amplifier_web").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        allowed_markers = allowed_lines.get(rel, set())
        lines = path.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            if not flag_i.search(line):
                continue
            window = "\n".join(lines[max(0, lineno - 2) : min(len(lines), lineno + 1)])
            if flag_b.search(window):
                continue
            if any(marker in window for marker in allowed_markers):
                continue
            offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert offenders == [], "Isolated (-I) Python invocations missing -B:\n" + "\n".join(offenders)
