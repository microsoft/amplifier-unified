"""Regression tests preventing Python bytecode writes into sealed consumer bundles.

Primary protection is explicit ``-B`` at every consumer interpreter entry point
and subprocess spawn: CPython imports a handful of bootstrap stdlib modules
(``encodings``) before ``site.py`` runs, so ``-B`` is required to guarantee zero
``.pyc`` files anywhere inside a stripped-bytecode sealed payload.

``_amplifier_no_bytecode.pth`` is defense-in-depth at site-packages root: even
if an older or external launcher — or a ``--system-site-packages`` virtualenv
created from a sealed bundle — invokes the bundle's Python without ``-B`` or
``PYTHONDONTWRITEBYTECODE=1`` (including under ``-I``), the hook checks
``sys.base_prefix`` and sets ``sys.dont_write_bytecode = True`` before any
application, third-party, or post-site stdlib module compiles bytecode.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from types import SimpleNamespace
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
PTH_SOURCE = ROOT / "amplifier_web" / "_amplifier_no_bytecode.pth"
_SKIP_STDLIB_DIRS = frozenset(
    {"__pycache__", "site-packages", "test", "idlelib", "tkinter", "turtledemo", "ensurepip"}
)


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}


def _create_venv(
    path: Path,
    *,
    base_python: Path | str = sys.executable,
    system_site_packages: bool = False,
) -> tuple[Path, Path]:
    args = [str(base_python), "-B", "-m", "venv", "--without-pip"]
    if system_site_packages:
        args.append("--system-site-packages")
    args.append(str(path))
    subprocess.run(args, check=True, env=_clean_env())
    site_packages = (
        path / "Lib" / "site-packages"
        if os.name == "nt"
        else next(path.glob("lib/python*/site-packages"))
    )
    python = path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return python, site_packages


def _copy_stdlib(src_stdlib: Path, dst_stdlib: Path) -> None:
    shutil.copytree(
        src_stdlib,
        dst_stdlib,
        symlinks=True,
        ignore=lambda _d, names: [n for n in names if n in _SKIP_STDLIB_DIRS],
    )


def _create_standalone_python(prefix: Path) -> tuple[Path, Path]:
    """Build a minimal disposable standalone Python prefix with stripped stdlib bytecode."""
    base = Path(sys.base_prefix)
    stdlib_src = Path(sysconfig.get_path("stdlib"))
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    prefix.mkdir(parents=True)

    if os.name == "nt":
        for entry in base.iterdir():
            if entry.is_file() and entry.suffix.lower() in {".exe", ".dll", ".cat"}:
                shutil.copy2(entry, prefix / entry.name)
        if (base / "DLLs").is_dir():
            shutil.copytree(base / "DLLs", prefix / "DLLs")
        _copy_stdlib(stdlib_src, prefix / "Lib")
        site_packages = prefix / "Lib" / "site-packages"
        site_packages.mkdir(parents=True, exist_ok=True)
        return prefix / "python.exe", site_packages

    bin_dst, lib_dst = prefix / "bin", prefix / "lib"
    bin_dst.mkdir()
    lib_dst.mkdir()
    src_exe = Path(sys._base_executable)
    for src_dir, dst_dir, pattern in ((base / "bin", bin_dst, "python*"), (base / "lib", lib_dst, "libpython*")):
        for entry in src_dir.glob(pattern):
            if entry.is_symlink() or entry.is_file():
                shutil.copy2(entry, dst_dir / entry.name, follow_symlinks=False)
    if not (bin_dst / src_exe.name).exists():
        shutil.copy2(src_exe, bin_dst / src_exe.name)
    _copy_stdlib(stdlib_src, lib_dst / ver)
    site_packages = lib_dst / ver / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    return bin_dst / src_exe.name, site_packages


def _prepare_sealed_payload(root: Path) -> tuple[Path, Path]:
    python, site_packages = _create_standalone_python(root / "python")
    (root / "bundle.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    (site_packages / "_amplifier_no_bytecode.pth").write_bytes(PTH_SOURCE.read_bytes())
    (site_packages / "probe_target.py").write_text("VALUE = 123\n", encoding="utf-8")
    return python, site_packages


def _add_synthetic_release_source(wheel_in: Path, wheel_out: Path, version: str, revision: str) -> None:
    """Copy a wheel into tmp_path and inject a synthetic release-source.json + RECORD row."""
    stamp_rel = "amplifier_web/release-source.json"
    stamp_bytes = (
        json.dumps(
            {
                "schema": 1,
                "repository": "microsoft/amplifier-unified",
                "version": version,
                "revision": revision,
            }
        )
        + "\n"
    ).encode("utf-8")
    digest = base64.urlsafe_b64encode(hashlib.sha256(stamp_bytes).digest()).rstrip(b"=").decode("ascii")

    with zipfile.ZipFile(wheel_in) as src, zipfile.ZipFile(wheel_out, "w", zipfile.ZIP_DEFLATED) as dst:
        record_name = next(name for name in src.namelist() if name.endswith(".dist-info/RECORD"))
        for info in src.infolist():
            if info.filename not in {record_name, stamp_rel}:
                dst.writestr(info, src.read(info.filename))
        dst.writestr(stamp_rel, stamp_bytes)
        rows = [
            row
            for row in csv.reader(io.StringIO(src.read(record_name).decode("utf-8")))
            if row and row[0] != stamp_rel
        ]
        rows.append([stamp_rel, f"sha256={digest}", str(len(stamp_bytes))])
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(rows)
        dst.writestr(record_name, buf.getvalue().encode("utf-8"))


@pytest.mark.parametrize("flags", [["-B"], ["-B", "-I"], ["-B", "-I", "-S"]])
def test_explicit_B_prevents_all_payload_bytecode_writes_including_stdlib(tmp_path: Path, flags: list[str]):
    """With -B, even a stripped-bytecode standalone payload stays 100% free of .pyc files."""
    payload = tmp_path / "payload"
    python, _ = _prepare_sealed_payload(payload)
    code = (
        "import sys; print(sys.dont_write_bytecode, sys.prefix == sys.base_prefix)"
        if "-S" in flags
        else "import sys, probe_target; print(sys.dont_write_bytecode, sys.prefix == sys.base_prefix, probe_target.VALUE)"
    )
    result = subprocess.run([str(python), *flags, "-c", code], capture_output=True, text=True, env=_clean_env(), check=True)
    assert result.stdout.strip() == ("True True" if "-S" in flags else "True True 123")
    assert list(payload.rglob("*.pyc")) == []


@pytest.mark.parametrize("flags", [[], ["-I"], ["-s"], ["-E"], ["-I", "-s"]])
def test_sealed_bundle_pth_disables_site_packages_bytecode_without_env_or_B(tmp_path: Path, flags: list[str]):
    """Inside a standalone sealed bundle, .pth prevents site-packages .pyc writes even under -I."""
    payload = tmp_path / "payload"
    python, site_packages = _prepare_sealed_payload(payload)
    result = subprocess.run(
        [str(python), *flags, "-c", "import sys, probe_target; print(sys.dont_write_bytecode, probe_target.VALUE)"],
        capture_output=True,
        text=True,
        env=_clean_env(),
        check=True,
    )
    assert result.stdout.strip() == "True 123"
    assert list(site_packages.rglob("*.pyc")) == []


@pytest.mark.parametrize("flags", [[], ["-I"], ["-E"]])
def test_sealed_bundle_pth_protects_system_site_packages_venv_from_sealed_base(tmp_path: Path, flags: list[str]):
    """A --system-site-packages venv created from a sealed bundle activates .pth via sys.base_prefix."""
    payload = tmp_path / "payload"
    sealed_python, site_packages = _prepare_sealed_payload(payload)
    venv_python, _ = _create_venv(
        tmp_path / "dev-venv",
        base_python=sealed_python,
        system_site_packages=True,
    )
    result = subprocess.run(
        [
            str(venv_python),
            *flags,
            "-c",
            "import sys, probe_target, asyncio; print(sys.dont_write_bytecode, sys.prefix != sys.base_prefix, probe_target.VALUE)",
        ],
        capture_output=True,
        text=True,
        env=_clean_env(),
        check=True,
    )
    assert result.stdout.strip() == "True True 123"
    assert list(site_packages.rglob("*.pyc")) == []
    assert [p for p in payload.rglob("*.pyc") if "asyncio" in p.parts] == []


@pytest.mark.parametrize(
    ("dirname", "with_sibling_manifest"),
    [
        ("dev-venv", False),
        (".venv", True),
        ("python", True),
    ],
)
def test_sealed_bundle_pth_is_noop_in_regular_or_editable_venvs(
    tmp_path: Path, dirname: str, with_sibling_manifest: bool
):
    """Dev/editable venvs built from a normal host Python stay untouched even beside an unrelated bundle.json."""
    if with_sibling_manifest:
        (tmp_path / "bundle.json").write_text('{"unrelated": true}\n', encoding="utf-8")
    python, site_packages = _create_venv(tmp_path / dirname)
    (site_packages / "_amplifier_no_bytecode.pth").write_bytes(PTH_SOURCE.read_bytes())

    result = subprocess.run(
        [str(python), "-c", "import sys; print(sys.dont_write_bytecode)"],
        capture_output=True,
        text=True,
        env=_clean_env(),
        check=True,
    )
    assert result.stdout.strip() == "False"


@pytest.mark.parametrize(
    ("dirname", "with_bundle_manifest"),
    [
        ("python", False),
        ("other-prefix", True),
    ],
)
def test_sealed_bundle_pth_is_noop_outside_canonical_bundle_layout(
    tmp_path: Path, dirname: str, with_bundle_manifest: bool
):
    """A standalone prefix without both name 'python' and adjacent bundle.json keeps normal bytecode behavior."""
    if with_bundle_manifest:
        (tmp_path / "bundle.json").write_text('{"unrelated": true}\n', encoding="utf-8")
    python, site_packages = _create_standalone_python(tmp_path / dirname)
    (site_packages / "_amplifier_no_bytecode.pth").write_bytes(PTH_SOURCE.read_bytes())

    result = subprocess.run(
        [str(python), "-c", "import sys; print(sys.dont_write_bytecode, sys.prefix == sys.base_prefix)"],
        capture_output=True,
        text=True,
        env=_clean_env(),
        check=True,
    )
    assert result.stdout.strip() == "False True"


def test_wheel_packages_pth_at_site_packages_root_and_passes_consumer_composition(tmp_path: Path):
    """Built universal wheel ships _amplifier_no_bytecode.pth at root without mutating the checkout."""
    from hatchling.builders.wheel import WheelBuilder
    from amplifier_web import __version__, consumer_composition as composition

    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    built_wheel = Path(next(WheelBuilder(str(ROOT)).build(directory=str(wheels_dir))))

    with zipfile.ZipFile(built_wheel) as archive:
        names = set(archive.namelist())
        assert "_amplifier_no_bytecode.pth" in names
        assert "amplifier_web/_amplifier_no_bytecode.pth" not in names
        assert archive.read("_amplifier_no_bytecode.pth") == PTH_SOURCE.read_bytes()
        has_stamp = "amplifier_web/release-source.json" in names
        revision = (
            json.loads(archive.read("amplifier_web/release-source.json"))["revision"]
            if has_stamp
            else "a" * 40
        )

    wheel = built_wheel
    if not has_stamp:
        wheel = tmp_path / built_wheel.name
        _add_synthetic_release_source(built_wheel, wheel, __version__, revision)

    app_zip = tmp_path / f"amplifier-application-{__version__}.zip"
    descriptor = composition.package_application(wheel, app_zip, version=__version__, revision=revision)
    assert any(row["path"] == "_amplifier_no_bytecode.pth" for row in descriptor["files"])
    composition.verify_application(wheel, app_zip, version=__version__, revision=revision)


def test_worker_commands_pass_no_bytecode_before_module(tmp_path: Path, monkeypatch):
    """Internal worker subprocess commands pass -B before -m at runtime."""
    from amplifier_web import automatic_naming_query, probe_process, update_retention, work_windows as work_windows_mod
    from amplifier_web.history_projection_process import ProcessProjector
    from amplifier_web.shell_query_owner import ShellQueryOwner

    def _assert_b_before_m(argv: tuple[str, ...] | list[str]) -> None:
        assert "-B" in argv and "-m" in argv and argv.index("-B") < argv.index("-m"), argv

    directory = SimpleNamespace(
        _sync_live=lambda _s: None, _live_values={}, _live_notices=[], _native_path="", _native_namespace=""
    )
    service = SimpleNamespace(
        data_dir=tmp_path, _native_history_lock=None, db=SimpleNamespace(in_transaction=False),
        directory=directory, _state={}, closed=False,
    )
    _assert_b_before_m(ProcessProjector(tmp_path)._command)
    _assert_b_before_m(ShellQueryOwner(SimpleNamespace(shell=SimpleNamespace(service=service)))._new_projector()._command)
    monkeypatch.setattr(work_windows_mod.sys, "platform", "linux")
    _assert_b_before_m(work_windows_mod.WorkWindows(service)._worker()._command)

    captured: list[tuple[str, ...]] = []

    class _CaptureProjector:
        def __init__(self, _data_dir, *, _command, **_kwargs):
            captured.append(tuple(_command))

        async def project(self, _inputs, *, key):
            return {"status": "complete", "durable": {}, "value": []}

        async def close(self):
            return None

    class _FakeStdin:
        def write(self, _data):
            return None

        async def drain(self):
            return None

        def close(self):
            return None

    class _FakeStream:
        def __init__(self, data: bytes):
            self._chunks = [data] if data else []

        async def read(self, _size=-1):
            return self._chunks.pop(0) if self._chunks else b""

    async def _fake_spawn(*argv, **_kwargs):
        captured.append(tuple(str(part) for part in argv))
        return SimpleNamespace(
            returncode=0,
            stdin=_FakeStdin(),
            stdout=_FakeStream(b'{"ok": true}'),
            stderr=_FakeStream(b""),
            wait=lambda: asyncio.sleep(0, 0),
        )

    monkeypatch.setattr(automatic_naming_query, "_stamp", lambda *_args: (0, 0, {}, {}))
    monkeypatch.setattr(probe_process, "spawn", _fake_spawn)
    monkeypatch.setattr(probe_process, "stop", lambda *_args: asyncio.sleep(0))

    async def _run():
        await automatic_naming_query.read_candidates(service, None, projector_factory=_CaptureProjector)
        await update_retention._probe_process("probe", {}, 5)

    asyncio.run(_run())
    assert len(captured) == 2
    for argv in captured:
        _assert_b_before_m(argv)


def _string_literals(node: ast.AST) -> set[str]:
    return {
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    }


def _collect_isolated_calls(source: str, rel: str, line_offset: int = 0) -> list[tuple[str, int, str, set[str]]]:
    found: list[tuple[str, int, str, set[str]]] = []
    seen: set[tuple[str, int]] = set()
    lines = source.splitlines()

    for node in ast.walk(ast.parse(source, filename=rel)):
        if isinstance(node, (ast.Call, ast.List, ast.Tuple)):
            literals = _string_literals(node)
            has_i = (
                "-I" in literals
                if isinstance(node, ast.Call)
                else any(isinstance(e, ast.Constant) and e.value == "-I" for e in node.elts)
            )
            if has_i and "-B" not in literals:
                lineno = line_offset + getattr(node, "lineno", 1)
                if (rel, lineno) not in seen:
                    seen.add((rel, lineno))
                    snippet = lines[getattr(node, "lineno", 1) - 1].strip() if lines else ""
                    found.append((rel, lineno, snippet, literals))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "-I" in node.value and "\n" in node.value:
            try:
                ast.parse(node.value)
            except SyntaxError:
                continue
            found.extend(_collect_isolated_calls(node.value, rel, line_offset=line_offset + getattr(node, "lineno", 1) - 1))
    return found


def test_isolated_python_subprocesses_pair_with_B():
    """Every -I command list/tuple or call in amplifier_web/ and consumer release scripts must pair with -B."""
    # Remote SSH commands and isolated test guests (never run host bundle Python).
    allowed_calls = {
        ("amplifier_web/test_job_guest.py", "supervise"),
        ("amplifier_web/test_job_transport.py", "python3"),
    }
    matched_allowlist: set[tuple[str, str]] = set()
    offenders: list[str] = []

    targets = sorted((ROOT / "amplifier_web").rglob("*.py")) + [ROOT / "scripts" / "windows_consumer_release.py"]
    for path in targets:
        rel = path.relative_to(ROOT).as_posix()
        for call_rel, lineno, snippet, literals in _collect_isolated_calls(path.read_text(encoding="utf-8"), rel):
            matched = [
                entry for entry in allowed_calls
                if entry[0] == call_rel and (entry[1] in literals or entry[1] in snippet)
            ]
            if matched:
                matched_allowlist.update(matched)
            else:
                offenders.append(f"{call_rel}:{lineno}: {snippet}")

    assert offenders == [], "Isolated (-I) Python invocations missing -B:\n" + "\n".join(offenders)
    assert matched_allowlist == allowed_calls, f"Stale allowlist entries: {allowed_calls - matched_allowlist}"
