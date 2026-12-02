#!/usr/bin/env python3
"""Build the pinned ARM64 Windows crypto prerequisite on a native release runner.

This is producer-only. The payload receives the resulting Python wheel and
OpenSSL notice, never vcpkg, its build tools or a consumer-time download step.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import sys
import urllib.request

REPOSITORY = "https://github.com/microsoft/vcpkg"
REVISION = "ba33ef1a2fb3c6519e819cd767bb8fd1677f1323"
TRIPLET = "arm64-windows-static-md"
TARGET = "windows-aarch64"
CMAKE_TOOLCHAIN_ENV = "CMAKE_TOOLCHAIN_FILE_aarch64_pc_windows_msvc"
CLANG_VERSION = "21.1.8"
CLANG_ARCHIVE = "LLVM-21.1.8-woa64.exe"
CLANG_URL = "https://github.com/llvm/llvm-project/releases/download/llvmorg-21.1.8/" + CLANG_ARCHIVE
CLANG_SHA256 = "1a770a49460b73667c1750b79f90e7027ead468f966c5d30e180cae19f61d91e"
CLANG_BYTES = 371698870
BUILD_VARIABLES = frozenset({
    "PATH", "INCLUDE", "LIB", "LIBPATH", "VCINSTALLDIR", "VCTOOLSINSTALLDIR",
    "VCTOOLSVERSION", "VSINSTALLDIR", "VISUALSTUDIOVERSION", "WINDOWSSDKDIR",
    "WINDOWSSDKVERSION", "WINDOWSSDKBINPATH", "WINDOWSSDKVERBINPATH",
    "UNIVERSALCRTSDKDIR", "UCRTVERSION", "VSCMD_ARG_HOST_ARCH", "VSCMD_ARG_TGT_ARCH",
})


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def coff_archive(path):
    """Reject another architecture and import libraries masquerading as static libs."""
    raw = Path(path).read_bytes()
    if not raw.startswith(b"!<arch>\n"):
        raise ValueError("Native prerequisite is not a COFF static archive")
    offset, objects = 8, 0
    while offset < len(raw):
        header = raw[offset:offset + 60]
        if len(header) != 60 or header[58:] != b"`\n":
            raise ValueError("Native prerequisite archive is truncated")
        name = header[:16].strip()
        size = int(header[48:58])
        body = raw[offset + 60:offset + 60 + size]
        if len(body) != size:
            raise ValueError("Native prerequisite member is truncated")
        offset += 60 + size + (size % 2)
        if name in {b"/", b"//", b"/SYM64/"}:
            continue
        if len(body) < 20:
            raise ValueError("Native prerequisite has a short object")
        machine = struct.unpack_from("<H", body)[0]
        if body[:4] == b"\0\0\xff\xff":
            # BigObj has version >=2; short import records are not static code.
            if struct.unpack_from("<H", body, 4)[0] < 2:
                raise ValueError("Native prerequisite contains dynamic imports")
            machine = struct.unpack_from("<H", body, 6)[0]
        if machine != 0xAA64:
            raise ValueError("Native prerequisite contains non-ARM64 code")
        objects += 1
    if objects == 0:
        raise ValueError("Native prerequisite contains no compiled objects")
    return {"machine": "ARM64", "objects": objects, "linkage": "static"}


def run(command, *, cwd, env):
    return subprocess.run([str(value) for value in command], cwd=cwd, env=env,
                          check=True, stdout=sys.stderr)


def native_pe(path):
    with Path(path).open("rb") as stream:
        header = stream.read(64)
        if len(header) != 64 or header[:2] != b"MZ":
            raise ValueError("Expected an ARM64 PE build tool")
        offset = struct.unpack_from("<I", header, 0x3c)[0]
        if not 64 <= offset <= 1024 * 1024:
            raise ValueError("Invalid ARM64 build tool header")
        stream.seek(offset)
        header = stream.read(6)
    if header != b"PE\0\0" + struct.pack("<H", 0xAA64):
        raise ValueError("The binding build tool is not native ARM64")


def binding_environment(output, base):
    """Extract a pinned producer-only Clang compatible with locked bindgen 0.70.

    Clang 22 changed typedef completeness, making that bindgen emit opaque
    structs. Preserve runtime package locks and use upstream's preceding LLVM.
    The installer container is extracted, never run or installed.
    """
    output = Path(output)
    archive, prefix = output / CLANG_ARCHIVE, output / "bindgen-clang"
    if archive.exists() or prefix.exists():
        raise ValueError("Use a new owned binding toolchain directory")
    executable = shutil.which("7z", path=base.get("PATH"))
    if not executable:
        executable = str(Path(base.get("ProgramFiles", "C:/Program Files")) / "7-Zip/7z.exe")
    extractor = Path(executable).resolve()
    if not extractor.is_file():
        raise ValueError("The native producer needs installed 7-Zip for LLVM extraction")
    received, checksum = 0, hashlib.sha256()
    with urllib.request.urlopen(CLANG_URL, timeout=120) as response, archive.open("xb") as stream:
        while data := response.read(1024 * 1024):
            received += len(data)
            if received > CLANG_BYTES:
                raise ValueError("LLVM build tool archive exceeds its pinned size")
            checksum.update(data)
            stream.write(data)
    if received != CLANG_BYTES or checksum.hexdigest() != CLANG_SHA256:
        raise ValueError("LLVM build tool archive differs from its published digest")
    prefix.mkdir()
    with (output / "bindgen-clang-extraction.log").open("xb") as log:
        subprocess.run([str(extractor), "x", "-y", "-bd", "-r", str(archive), "-o" + str(prefix),
                        "bin/clang.exe", "bin/libclang.dll", "lib/clang/21/include/*"],
                       cwd=output, env=base, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=180)
    compiler, library = prefix / "bin/clang.exe", prefix / "bin/libclang.dll"
    for path in (compiler, library):
        if not path.is_file() or not path.resolve().is_relative_to(prefix.resolve()):
            raise ValueError("Pinned LLVM extraction is missing its selected build tool")
        native_pe(path)
    headers = prefix / "lib/clang/21/include"
    if not (headers / "stddef.h").is_file():
        raise ValueError("Pinned LLVM extraction is missing its matching resource headers")
    version = subprocess.check_output([str(compiler), "--version"], env=base, cwd=output,
                                      text=True, timeout=30)
    match = re.search(r"\bclang version ([0-9]+\.[0-9]+\.[0-9]+)\b", version)
    if not match or match[1] != CLANG_VERSION:
        raise ValueError("The extracted binding compiler differs from pinned LLVM")
    files = []
    for path in sorted(prefix.rglob("*")):
        if path.is_symlink() or not path.resolve().is_relative_to(prefix.resolve()):
            raise ValueError("Pinned LLVM extraction contains an aliased file")
        if path.is_file():
            files.append({"path": path.relative_to(prefix).as_posix(), "sha256": digest(path)})
    archive.unlink()
    environment = {"LIBCLANG_PATH": str(library), "CLANG_PATH": str(compiler)}
    receipt = {"version": CLANG_VERSION, "archive": CLANG_URL, "archiveSha256": CLANG_SHA256,
               "archiveBytes": received, "extractorSha256": digest(extractor), "machine": "ARM64",
               "compilerSha256": digest(compiler), "librarySha256": digest(library),
               "files": files, "archiveRemoved": not archive.exists()}
    return environment, receipt


def developer_environment(output, base):
    """Select installed ARM64 tools without guessing a Visual Studio generator.

    The locked primp build uses cmake-rs 0.1.54, whose automatic VS discovery
    predates the hosted runner's VS 18. Its documented CMAKE_GENERATOR override
    supports Ninja; the installed developer script supplies the matching SDK
    and compiler environment. This affects producer subprocesses only.
    """
    vswhere = Path(base.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft Visual Studio/Installer/vswhere.exe"
    if not vswhere.is_file():
        raise ValueError("The native runner has no installed Visual Studio locator")
    selected = json.loads(subprocess.check_output(
        [str(vswhere), "-latest", "-products", "*", "-format", "json", "-utf8"],
        encoding="utf-8", env=base, cwd=output, timeout=30))
    if len(selected) != 1:
        raise ValueError("Select one installed Visual Studio build environment")
    installation = Path(selected[0]["installationPath"]).resolve()
    script = installation / "Common7/Tools/VsDevCmd.bat"
    if not script.is_file():
        raise ValueError("The selected Visual Studio has no developer environment script")
    # The shell text is constant. Only the installed script path is passed via
    # the environment, never concatenated into a command or printed with SET.
    log = Path(output) / "developer-environment.log"
    command_file = Path(output) / "select-developer-tools.cmd"
    command_file.write_text('@echo off\ncall "%CONSUMER_VSDEV%" -no_logo -arch=arm64 -host_arch=arm64 >"%CONSUMER_VSDEV_LOG%" 2>&1\n'
                            'if errorlevel 1 exit /b 1\nset\n', encoding="ascii")
    capture_env = dict(base, CONSUMER_VSDEV=str(script), CONSUMER_VSDEV_LOG=str(log))
    result = subprocess.run(
        [base.get("COMSPEC", "cmd.exe"), "/d", "/c", str(command_file)],
        env=capture_env, cwd=output, capture_output=True, text=True, timeout=120,
        errors="replace")
    if result.returncode:
        # The log contains only the developer command's diagnostic, never SET.
        detail = log.read_text(errors="replace")[-2048:] if log.is_file() else result.stderr[-2048:]
        raise ValueError("The installed Visual Studio could not select native ARM64 tools: " + detail)
    environment = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.upper() in BUILD_VARIABLES:
            environment[key.upper()] = value
    if environment.get("VSCMD_ARG_TGT_ARCH", "").lower() != "arm64" or environment.get("VSCMD_ARG_HOST_ARCH", "").lower() != "arm64":
        raise ValueError("The selected developer environment is not native ARM64")
    tools = Path(environment.get("VCTOOLSINSTALLDIR", ""))
    compiler = tools / "bin/Hostarm64/arm64/cl.exe"
    if not compiler.is_file() or not compiler.resolve().is_relative_to(installation):
        raise ValueError("The ARM64 compiler is missing from the selected Visual Studio")
    linker = compiler.with_name("link.exe")
    if not linker.is_file() or not linker.resolve().is_relative_to(installation):
        raise ValueError("The ARM64 linker is missing from the selected Visual Studio")
    # A later Git Bash step prepends its own coreutils link.exe to PATH. Cargo
    # must keep the selected native MSVC linker for this host/target triple.
    environment["CARGO_TARGET_AARCH64_PC_WINDOWS_MSVC_LINKER"] = str(linker)
    ninja = shutil.which("ninja", path=environment.get("PATH"))
    if not ninja:
        bundled = installation / "Common7/IDE/CommonExtensions/Microsoft/CMake/Ninja/ninja.exe"
        if bundled.is_file():
            ninja = str(bundled)
    if not ninja:
        raise ValueError("The native ARM64 producer requires installed Ninja")
    ninja = Path(ninja).resolve()
    environment["PATH"] = str(ninja.parent) + os.pathsep + environment["PATH"]
    environment["CMAKE_GENERATOR"] = "Ninja"
    probe = dict(base, **environment)
    version = subprocess.check_output([str(ninja), "--version"], env=probe,
                                      cwd=output, text=True, timeout=30).strip()
    # Locked boring-sys2 already uses portable C for Windows cross-builds, but
    # skips that setting when host == target. cmake-rs supports this native
    # target-specific toolchain file. Preserve the selected compilers because
    # cmake-rs delegates compiler selection when a toolchain file is supplied.
    compiler_path = compiler.as_posix()
    delimiter = "="
    while "]" + delimiter + "]" in compiler_path:
        delimiter += "="
    quoted_compiler = "[" + delimiter + "[" + compiler_path + "]" + delimiter + "]"
    cmake_toolchain = Path(output) / "windows-arm64-portable-crypto.cmake"
    cmake_toolchain.write_text(
        'set(OPENSSL_NO_ASM ON CACHE BOOL "Use upstream portable crypto" FORCE)\n'
        + "".join(f'set({name} {quoted_compiler} CACHE FILEPATH "" FORCE)\n'
                  for name in ("CMAKE_C_COMPILER", "CMAKE_CXX_COMPILER")),
        encoding="utf-8")
    environment[CMAKE_TOOLCHAIN_ENV] = str(cmake_toolchain)
    receipt = {"generator": "Ninja", "hostArchitecture": "arm64", "targetArchitecture": "arm64",
               "visualStudioVersion": selected[0].get("installationVersion"),
               "compilerVersion": environment.get("VCTOOLSVERSION"),
               "compilerSha256": digest(compiler), "developerScriptSha256": digest(script),
               "linkerSha256": digest(linker), "linkerTarget": "aarch64-pc-windows-msvc",
               "ninjaVersion": version, "ninjaSha256": digest(ninja),
               "cmakeToolchain": {"file": cmake_toolchain.name, "sha256": digest(cmake_toolchain),
                                  "target": "aarch64-pc-windows-msvc",
                                  "options": {"OPENSSL_NO_ASM": "ON",
                                              "CMAKE_C_COMPILER": compiler_path,
                                              "CMAKE_CXX_COMPILER": compiler_path}}}
    return environment, receipt


def prepare(output):
    if sys.platform != "win32" or platform.machine().lower() not in {"arm64", "aarch64"}:
        raise ValueError("Use the native ARM64 Windows release runner")
    output = Path(output).resolve()
    if output.exists():
        raise ValueError("Use a new private prerequisite build directory")
    output.mkdir(parents=True)
    developer, toolchain = developer_environment(output, os.environ)
    binding, binding_receipt = binding_environment(output, dict(os.environ, **developer))
    developer.update(binding)
    toolchain["bindingCompiler"] = binding_receipt
    tree = output / "vcpkg"
    env = dict(os.environ, VCPKG_DISABLE_METRICS="1", VCPKG_BINARY_SOURCES="clear",
               VCPKG_ROOT=str(tree), CONSUMER_VCPKG_ROOT=str(tree), GIT_TERMINAL_PROMPT="0")
    env.update(developer)
    git = shutil.which("git")
    if not git:
        raise ValueError("The native release runner needs Git")
    run([git, "init", tree], cwd=output, env=env)
    run([git, "-C", tree, "fetch", "--depth=1", REPOSITORY, REVISION], cwd=output, env=env)
    run([git, "-C", tree, "checkout", "--detach", "FETCH_HEAD"], cwd=output, env=env)
    actual = subprocess.check_output([git, "-C", str(tree), "rev-parse", "HEAD"], text=True).strip()
    if actual != REVISION:
        raise ValueError("vcpkg build source differs from its selected commit")
    manifest = {"name": "amplifier-consumer-native-build", "version-string": "1",
                "builtin-baseline": REVISION, "dependencies": ["openssl"]}
    (output / "vcpkg.json").write_text(json.dumps(manifest, indent=2) + "\n")
    run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "& (Join-Path $env:CONSUMER_VCPKG_ROOT 'bootstrap-vcpkg.bat') -disableMetrics; exit $LASTEXITCODE"],
        cwd=output, env=env)
    executable = tree / "vcpkg.exe"
    run([executable, "install", "--triplet=" + TRIPLET, "--host-triplet=arm64-windows",
         "--x-manifest-root=" + str(output), "--x-install-root=" + str(output / "installed"),
         "--x-buildtrees-root=" + str(output / "buildtrees"),
         "--x-packages-root=" + str(output / "packages"),
         "--downloads-root=" + str(output / "downloads"), "--binarysource=clear"], cwd=output, env=env)
    prefix = output / "installed" / TRIPLET
    libraries = []
    for name in ("libcrypto.lib", "libssl.lib"):
        path = prefix / "lib" / name
        libraries.append({"path": path.relative_to(output).as_posix(), "sha256": digest(path),
                          **coff_archive(path)})
    notice = prefix / "share/openssl/copyright"
    if not notice.is_file() or not notice.read_text().strip():
        raise ValueError("OpenSSL prerequisite has no redistributable license notice")
    environment = {**developer, "OPENSSL_DIR": str(prefix), "OPENSSL_STATIC": "1",
                   "VCPKG_ROOT": str(tree), "VCPKGRS_TRIPLET": TRIPLET}
    receipt = {"schema_version": 1, "target": TARGET, "repository": REPOSITORY,
               "revision": REVISION, "triplet": TRIPLET, "libraries": libraries,
               "notice": {"path": notice.relative_to(output).as_posix(), "sha256": digest(notice)},
               "toolSha256": digest(executable), "toolchain": toolchain, "environment": environment}
    path = output / "native-prerequisites.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n")
    if os.environ.get("GITHUB_ENV"):
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as stream:
            for key, value in environment.items():
                if "\n" in value or "\r" in value:
                    raise ValueError("Invalid native prerequisite path")
                stream.write(key + "=" + value + "\n")
    return receipt


def capture(receipt_path, payload, target):
    """Bind exact native input bytes and redistribute their notice before sealing."""
    receipt_path = Path(receipt_path).resolve()
    value = json.loads(receipt_path.read_bytes())
    if any(value.get(key) != expected for key, expected in {
        "schema_version": 1, "target": target, "repository": REPOSITORY,
        "revision": REVISION, "triplet": TRIPLET}.items()) or target != TARGET:
        raise ValueError("Unrecognized native prerequisite selection")
    root = receipt_path.parent
    rows = value.get("libraries", [])
    if len(rows) != 2 or {Path(row["path"]).name for row in rows} != {"libssl.lib", "libcrypto.lib"}:
        raise ValueError("Native prerequisite is missing the static crypto libraries")
    for row in [*rows, value["notice"]]:
        path = root / row["path"]
        if path.is_symlink() or not path.resolve().is_relative_to(root) or digest(path) != row["sha256"]:
            raise ValueError("Native prerequisite bytes changed")
    for row in rows:
        if any(row.get(key) != detail for key, detail in coff_archive(root / row["path"]).items()):
            raise ValueError("Native prerequisite architecture receipt changed")
    destination = Path(payload) / "licenses/OpenSSL.txt"
    destination.parent.mkdir(exist_ok=True)
    shutil.copyfile(root / value["notice"]["path"], destination)
    return {key: value[key] for key in ("schema_version", "target", "repository", "revision", "triplet",
                                      "libraries", "notice", "toolSha256")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(json.dumps(prepare(parser.parse_args().output)))
