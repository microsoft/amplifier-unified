import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess

import pytest

spec = importlib.util.spec_from_file_location("consumer_native_prerequisites", Path(__file__).parents[1] / "scripts/prepare_consumer_native_prerequisites.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


def archive(path, machine=0xAA64, *, import_record=False):
    body = (struct.pack("<HHHH", 0, 0xFFFF, 0, machine) if import_record
            else struct.pack("<H", machine)) + bytes(24)
    header = ("crypto.obj/".ljust(16) + "0".ljust(12) + "0".ljust(6) + "0".ljust(6)
              + "100644".ljust(8) + str(len(body)).ljust(10) + "`\n").encode()
    path.write_bytes(b"!<arch>\n" + header + body)
    return path


def test_static_archive_requires_native_arm64_code(tmp_path):
    path = archive(tmp_path / "crypto.lib")
    assert native.coff_archive(path) == {"machine": "ARM64", "objects": 1, "linkage": "static"}
    archive(path, 0x8664)
    with pytest.raises(ValueError, match="non-ARM64"):
        native.coff_archive(path)
    archive(path, import_record=True)
    with pytest.raises(ValueError, match="dynamic imports"):
        native.coff_archive(path)
    path.write_bytes(b"!<arch>\n")
    with pytest.raises(ValueError, match="no compiled"):
        native.coff_archive(path)


def receipt(root):
    rows = []
    for name in ("libcrypto.lib", "libssl.lib"):
        path = archive(root / name)
        rows.append({"path": name, "sha256": native.digest(path), **native.coff_archive(path)})
    notice = root / "notice.txt"
    notice.write_text("Synthetic OpenSSL license witness\n")
    value = {"schema_version": 1, "target": native.TARGET, "repository": native.REPOSITORY,
             "revision": native.REVISION, "triplet": native.TRIPLET, "libraries": rows,
             "notice": {"path": notice.name, "sha256": native.digest(notice)},
             "toolSha256": "a" * 64, "environment": {"OPENSSL_DIR": str(root)}}
    path = root / "receipt.json"
    path.write_text(json.dumps(value))
    return path


def test_payload_keeps_bound_notice_and_input_identity_without_build_environment(tmp_path):
    path = receipt(tmp_path)
    payload = tmp_path / "payload"; payload.mkdir()
    value = native.capture(path, payload, native.TARGET)
    assert (payload / "licenses/OpenSSL.txt").read_bytes() == (tmp_path / "notice.txt").read_bytes()
    assert value["revision"] == native.REVISION
    assert "environment" not in value
    with pytest.raises(ValueError, match="selection"):
        native.capture(path, payload, "windows-x86_64")


@pytest.mark.parametrize("changed", ["libcrypto.lib", "notice.txt"])
def test_modified_native_library_or_notice_cannot_enter_payload(tmp_path, changed):
    path = receipt(tmp_path)
    (tmp_path / changed).write_bytes(b"replacement")
    payload = tmp_path / "payload"; payload.mkdir()
    with pytest.raises(ValueError, match="bytes changed"):
        native.capture(path, payload, native.TARGET)
    assert not list(payload.iterdir())


def developer_fixture(tmp_path, monkeypatch, *, target="arm64", compiler=True, linker=True,
                      installation_name="Visual Studio/18/Enterprise"):
    program_files = tmp_path / "Program Files (x86)"
    locator = program_files / "Microsoft Visual Studio/Installer/vswhere.exe"
    locator.parent.mkdir(parents=True); locator.write_bytes(b"locator")
    installation = tmp_path / installation_name
    script = installation / "Common7/Tools/VsDevCmd.bat"
    script.parent.mkdir(parents=True); script.write_bytes(b"installed developer setup")
    tools = installation / "VC/Tools/MSVC/14.52"
    cl = tools / "bin/Hostarm64/arm64/cl.exe"
    if compiler:
        cl.parent.mkdir(parents=True); cl.write_bytes(b"selected compiler")
    if linker:
        link = cl.with_name("link.exe")
        link.parent.mkdir(parents=True, exist_ok=True); link.write_bytes(b"selected linker")
    ninja = installation / "Common7/IDE/CommonExtensions/Microsoft/CMake/Ninja/ninja.exe"
    ninja.parent.mkdir(parents=True); ninja.write_bytes(b"selected ninja")
    calls = []

    def check_output(command, **kwargs):
        calls.append(command)
        if command[0] == str(locator):
            return json.dumps([{"installationPath": str(installation), "installationVersion": "18.0.1"}])
        assert command == [str(ninja), "--version"]
        assert kwargs["env"]["CMAKE_GENERATOR"] == "Ninja"
        return "1.13.1\n"

    def run(command, **kwargs):
        calls.append(command)
        command_file = Path(command[-1])
        assert command_file.name == 'select-developer-tools.cmd'
        assert 'call "%CONSUMER_VSDEV%" -no_logo -arch=arm64 -host_arch=arm64' in command_file.read_text()
        assert str(script) not in command_file.read_text()
        assert kwargs["env"]["CONSUMER_VSDEV"] == str(script)
        return subprocess.CompletedProcess(command, 0, stdout=(
            f"Path={tools}\nVCToolsInstallDir={tools}\nVCToolsVersion=14.52\n"
            f"VSCMD_ARG_TGT_ARCH={target}\nVSCMD_ARG_HOST_ARCH=arm64\n"
            "INCLUDE=selected sdk\nLIB=selected libs\nVisualStudioVersion=18.0\n"
            "UNRELATED_SECRET=must not be copied\n"), stderr="")

    monkeypatch.setattr(native.subprocess, "check_output", check_output)
    monkeypatch.setattr(native.subprocess, "run", run)
    monkeypatch.setattr(native.shutil, "which", lambda *args, **kwargs: None)
    return {"ProgramFiles(x86)": str(program_files)}, calls


def test_native_developer_environment_uses_installed_tools_and_ninja_without_copying_secrets(tmp_path, monkeypatch):
    base, calls = developer_fixture(tmp_path, monkeypatch)
    environment, receipt = native.developer_environment(tmp_path, base)
    assert environment["CMAKE_GENERATOR"] == "Ninja"
    assert environment["VISUALSTUDIOVERSION"] == "18.0"
    assert "UNRELATED_SECRET" not in environment
    assert receipt["visualStudioVersion"] == "18.0.1"
    assert receipt["ninjaVersion"] == "1.13.1"
    assert len(receipt["compilerSha256"]) == 64
    assert receipt["linkerTarget"] == "aarch64-pc-windows-msvc"
    assert receipt["linkerSha256"] == native.digest(environment["CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER"])
    assert "environment" not in receipt
    assert len(calls) == 3


def test_arm_linker_selection_survives_git_bash_path_precedence(tmp_path, monkeypatch):
    from scripts.materialize_consumer_inputs import build_environment

    base, _ = developer_fixture(tmp_path, monkeypatch)
    environment, receipt = native.developer_environment(tmp_path, base)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    # The original failed runner found this unrelated program before MSVC.
    monkeypatch.setenv("PATH", str(tmp_path / "Git/usr/bin") + os.pathsep + environment["PATH"])
    actual = build_environment()
    selected = Path(actual["CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER"])
    assert selected.name == "link.exe"
    assert selected.parent == Path(environment["VCTOOLSINSTALLDIR"]) / "bin/Hostarm64/arm64"
    assert native.digest(selected) == receipt["linkerSha256"]
    assert actual["PATH"].startswith(str(tmp_path / "Git/usr/bin") + os.pathsep)
    toolchain = Path(actual["CMAKE_TOOLCHAIN_FILE_aarch64_pc_windows_msvc"])
    assert native.digest(toolchain) == receipt["cmakeToolchain"]["sha256"]
    assert receipt["cmakeToolchain"]["target"] == "aarch64-pc-windows-msvc"
    assert "CMAKE_TOOLCHAIN_FILE" not in environment


def test_portable_crypto_toolchain_loads_selected_compilers_without_path_expansion(tmp_path, monkeypatch):
    cmake, run = shutil.which("cmake"), subprocess.run
    if cmake is None:
        pytest.skip("CMake is required to evaluate the producer toolchain")
    base, _ = developer_fixture(tmp_path, monkeypatch,
                                installation_name="Visual Studio/${not_a_variable};]==]/18")
    environment, receipt = native.developer_environment(tmp_path, base)
    toolchain = Path(environment[native.CMAKE_TOOLCHAIN_ENV])
    probe = tmp_path / "read-toolchain.cmake"
    probe.write_text('include("${TOOLCHAIN}")\n'
                     'file(WRITE "${OUTPUT}" "${OPENSSL_NO_ASM}\\n${CMAKE_C_COMPILER}\\n${CMAKE_CXX_COMPILER}\\n")\n')
    result = tmp_path / "selected-tools.txt"
    run([cmake, "-DTOOLCHAIN=" + str(toolchain), "-DOUTPUT=" + str(result), "-P", str(probe)],
        check=True, capture_output=True, text=True)
    compiler = (Path(environment["VCTOOLSINSTALLDIR"]) / "bin/Hostarm64/arm64/cl.exe").as_posix()
    assert result.read_text().splitlines() == ["ON", compiler, compiler]
    assert receipt["cmakeToolchain"]["options"] == {
        "OPENSSL_NO_ASM": "ON", "CMAKE_C_COMPILER": compiler, "CMAKE_CXX_COMPILER": compiler}
    workflow = (Path(__file__).parents[1] / ".github/workflows/consumer-host-candidates.yml").read_text()
    assert "consumer-native-prerequisites/" + toolchain.name in workflow


@pytest.mark.parametrize("kwargs,match", [({"target": "x64"}, "not native ARM64"),
                                         ({"compiler": False}, "compiler is missing"),
                                         ({"linker": False}, "linker is missing")])
def test_wrong_architecture_or_missing_compiler_fails_before_materialization(tmp_path, monkeypatch, kwargs, match):
    base, calls = developer_fixture(tmp_path, monkeypatch, **kwargs)
    with pytest.raises(ValueError, match=match):
        native.developer_environment(tmp_path, base)
    assert len(calls) == 2


def binding_fixture(tmp_path, monkeypatch, *, content=b"official archive", machine=0xAA64,
                    version="21.1.8", headers=True):
    extractor = tmp_path / "installed-7z.exe"
    extractor.write_bytes(b"installed extractor")
    monkeypatch.setattr(native.shutil, "which", lambda *args, **kwargs: str(extractor))
    monkeypatch.setattr(native, "CLANG_BYTES", len(b"official archive"))
    monkeypatch.setattr(native, "CLANG_SHA256", hashlib.sha256(b"official archive").hexdigest())
    monkeypatch.setattr(native.urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(content))
    calls = []

    def extract(command, **kwargs):
        calls.append(command)
        assert command[0] == str(extractor) and command[1] == "x"
        assert command[-3:] == ["bin/clang.exe", "bin/libclang.dll", "lib/clang/21/include/*"]
        prefix = Path(next(arg[2:] for arg in command if arg.startswith("-o")))
        (prefix / "bin").mkdir()
        raw = bytearray(128)
        raw[:2] = b"MZ"; struct.pack_into("<I", raw, 0x3c, 64)
        raw[64:68] = b"PE\0\0"; struct.pack_into("<H", raw, 68, machine)
        for name in ("clang.exe", "libclang.dll"):
            (prefix / "bin" / name).write_bytes(raw)
        if headers:
            path = prefix / "lib/clang/21/include/stddef.h"
            path.parent.mkdir(parents=True); path.write_text("original matching header")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(native.subprocess, "run", extract)
    monkeypatch.setattr(native.subprocess, "check_output", lambda *args, **kwargs: "clang version " + version + "\n")
    return calls


def test_pinned_binding_tools_are_extracted_not_installed_and_survive_materialization(tmp_path, monkeypatch):
    from scripts.materialize_consumer_inputs import build_environment

    calls = binding_fixture(tmp_path, monkeypatch)
    environment, receipt = native.binding_environment(tmp_path, {})
    assert len(calls) == 1
    assert environment == {"LIBCLANG_PATH": str(tmp_path / "bindgen-clang/bin/libclang.dll"),
                           "CLANG_PATH": str(tmp_path / "bindgen-clang/bin/clang.exe")}
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    assert {key: build_environment()[key] for key in environment} == environment
    assert receipt["version"] == "21.1.8" and receipt["machine"] == "ARM64"
    assert receipt["archiveRemoved"] and not (tmp_path / native.CLANG_ARCHIVE).exists()
    assert {row["path"] for row in receipt["files"]} == {
        "bin/clang.exe", "bin/libclang.dll", "lib/clang/21/include/stddef.h"}
    assert receipt["librarySha256"] == native.digest(environment["LIBCLANG_PATH"])


@pytest.mark.parametrize("kwargs,match,extracted", [
    ({"content": b"changed archive!"}, "published digest", False),
    ({"content": b"longer unofficial archive"}, "pinned size", False),
    ({"machine": 0x8664}, "not native ARM64", True),
    ({"version": "22.1.8"}, "differs from pinned LLVM", True),
    ({"headers": False}, "matching resource headers", True),
])
def test_changed_binding_tool_inputs_fail_before_any_payload_build(tmp_path, monkeypatch, kwargs, match, extracted):
    calls = binding_fixture(tmp_path, monkeypatch, **kwargs)
    with pytest.raises(ValueError, match=match):
        native.binding_environment(tmp_path, {})
    assert bool(calls) is extracted
