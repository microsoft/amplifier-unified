"""Finite native toolchain diagnosis; never builds or qualifies a consumer payload."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from prepare_consumer_native_prerequisites import binding_environment, developer_environment

SOURCE = "https://files.pythonhosted.org/packages/source/p/primp/primp-0.15.0.tar.gz"
SOURCE_SHA256 = "1af8ea4b15f57571ff7fc5e282a82c5eb69bc695e19b8ddeeda324397965b30a"
LOCKED = {
    "bindgen": ("0.70.1", "f49d8fed880d473ea71efb9bf597651e77201bdd4893efe54c9e5d65ae04ce6f"),
    "clang-sys": ("1.8.1", "0b023947811758c97c59bf9d1c188fd619ad4718dcaa767947df1cadb14f39f4"),
}
# Exact reduced header in rust-lang/rust-bindgen#3275. The diagnostic's dependency
# lock is a byte-identical subset of primp's original lock, with only this local
# root added. No primp, BoringSSL, OpenSSL or application build is performed.
PROBE = r'''
fn main() {
    let output = std::env::args().nth(1).expect("bindings output required");
    println!("clangVersion={}", bindgen::clang_version().full);
    println!("library={}", clang_sys::get_library().unwrap().path().display());
    let bindings = bindgen::Builder::default()
        .rust_target(bindgen::RustTarget::Stable_1_68)
        .layout_tests(false).generate_comments(false)
        .formatter(bindgen::Formatter::None)
        .header_contents("reproducer.h", "typedef struct cbb_st CBB;\nstruct cbb_st { int x; };\n")
        .clang_arg("--target=aarch64-pc-windows-msvc")
        .generate().expect("binding generation failed");
    let text = bindings.to_string();
    let tokens: String = text.split_whitespace().collect();
    println!("hasFields={}", tokens.contains("pubx:") && !tokens.contains("pub_address:"));
    bindings.write_to_file(output).expect("retain generated bindings");
}
'''


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def source_files(raw, destination):
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError("Original primp source digest differs")
    selected = ("Cargo.toml", "Cargo.lock", "src/lib.rs")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for relative in selected:
            member = archive.getmember("primp-0.15.0/" + relative)
            if not member.isfile() or not 0 < member.size < 1024 * 1024:
                raise ValueError("Expected a bounded original source file")
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.extractfile(member).read())
    locked = tomllib.loads((destination / "Cargo.lock").read_text())
    for name, (version, checksum) in LOCKED.items():
        rows = [row for row in locked["package"] if row["name"] == name]
        if len(rows) != 1 or rows[0].get("version") != version or rows[0].get("checksum") != checksum:
            raise ValueError("Binding dependency differs from the original primp lock")
    return {name: digest(destination / name) for name in selected}


def library_identity(path):
    raw = path.read_bytes()
    if len(raw) < 64 or raw[:2] != b"MZ":
        raise ValueError("Expected a native PE library")
    offset = struct.unpack_from("<I", raw, 0x3c)[0]
    if offset > len(raw) - 26 or raw[offset:offset + 4] != b"PE\0\0":
        raise ValueError("Invalid native PE library")
    machine = struct.unpack_from("<H", raw, offset + 4)[0]
    return {"path": str(path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "machine": hex(machine), "nativeArm64": machine == 0xAA64}


def probe_project(source, destination):
    """Use original package records, without selecting a Cargo build dependency as a root."""
    original = (source / "Cargo.lock").read_text()
    prefix, *blocks = original.split("[[package]]\n")
    packages = {}
    for block in blocks:
        row, = tomllib.loads("[[package]]\n" + block)["package"]
        identity = row["name"], row["version"]
        if identity in packages:
            raise ValueError("Ambiguous original locked package")
        packages[identity] = row, block
    pending = [(name, selection[0]) for name, selection in LOCKED.items()]
    selected = {}
    while pending:
        identity = pending.pop()
        if identity in selected:
            continue
        row, block = packages[identity]
        selected[identity] = block
        for dependency in row.get("dependencies", []):
            parts = dependency.split()
            matches = [key for key in packages if key[0] == parts[0] and (len(parts) == 1 or key[1] == parts[1])]
            if len(matches) != 1:
                raise ValueError("Ambiguous original dependency: " + dependency)
            pending.extend(matches)
    destination.mkdir()
    # boring-sys2 enables bindgen's runtime feature with defaults disabled.
    manifest = ('[package]\nname = "consumer-arm-bindgen-probe"\nversion = "0.0.0"\nedition = "2021"\n'
                '[dependencies]\nbindgen = { version = "=0.70.1", default-features = false, features = ["runtime"] }\n'
                'clang-sys = { version = "=1.8.1", features = ["runtime"] }\n')
    (destination / "Cargo.toml").write_text(manifest)
    root = '[[package]]\nname = "consumer-arm-bindgen-probe"\nversion = "0.0.0"\ndependencies = ["bindgen", "clang-sys"]\n\n'
    (destination / "Cargo.lock").write_text(prefix + ''.join("[[package]]\n" + selected[key] for key in sorted(selected)) + root)
    (destination / "src").mkdir()
    (destination / "src/main.rs").write_text(PROBE, encoding="utf-8")
    return {"packages": [{"name": key[0], "version": key[1], "checksum": packages[key][0]["checksum"]}
                         for key in sorted(selected)], "lockSha256": digest(destination / "Cargo.lock")}


def run(command, *, env, cwd, log, timeout):
    with log.open("xb") as stream:
        result = subprocess.run([str(value) for value in command], env=env, cwd=cwd,
                                stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"Native diagnostic command failed ({result.returncode}); see {log.name}")


def probe(output, work):
    if (sys.platform != "win32" or platform.machine().lower() not in {"arm64", "aarch64"}
            or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise ValueError("Use only the selected hosted Windows ARM diagnostic job")
    if output.exists() or work.exists() or output == work or output.is_relative_to(work):
        raise ValueError("Use separate new owned output and work directories")
    output.mkdir(parents=True)
    work.mkdir(parents=True)
    result = {"schemaVersion": 1, "productQualified": False, "probeCompleted": False,
              "runId": os.environ["GITHUB_RUN_ID"], "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
              "source": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "target": "windows-aarch64", "probes": []}
    try:
        developer, toolchain = developer_environment(work, os.environ)
        result["toolchain"] = toolchain
        env = dict(os.environ, **developer)
        env.pop("LIBCLANG_PATH", None)
        result["originalLibraryOverride"] = os.environ.get("LIBCLANG_PATH")
        result["llvmConfigOverride"] = os.environ.get("LLVM_CONFIG_PATH")
        result["rust"] = subprocess.check_output(["rustc", "-vV"], env=env, text=True, timeout=30)
        if "host: aarch64-pc-windows-msvc" not in result["rust"]:
            raise ValueError("The diagnostic Rust host is not native ARM64")
        candidates = [("default", None),
                      ("standalone", Path(env.get("ProgramFiles", "C:/Program Files")) / "LLVM/bin/libclang.dll"),
                      ("visual-studio", Path(env["VSINSTALLDIR"]) / "VC/Tools/Llvm/ARM64/bin/libclang.dll")]
        result["installedLibraries"] = [library_identity(path) for _, path in candidates if path is not None and path.is_file()]
        pinned, result["pinnedBindingToolchain"] = binding_environment(work, env)
        shutil.copyfile(work / "bindgen-clang-extraction.log", output / "bindgen-clang-extraction.log")
        candidates.append(("pinned-llvm21", Path(pinned["LIBCLANG_PATH"])))
        source = work / "source"
        with urllib.request.urlopen(SOURCE, timeout=60) as response:
            raw = response.read(8 * 1024 * 1024)
        result["sourceArchiveSha256"] = SOURCE_SHA256
        result["originalSources"] = source_files(raw, source)
        project = work / "probe"
        result["probeDependencies"] = probe_project(source, project)
        shutil.copyfile(project / "Cargo.lock", output / "diagnostic-subset.lock")
        build = work / "target"
        run(["cargo", "build", "--locked", "--manifest-path", project / "Cargo.toml",
             "--target", "aarch64-pc-windows-msvc", "--target-dir", build],
            env=env, cwd=work, log=output / "locked-library-build.log", timeout=480)
        if result["originalSources"] != {name: digest(source / name) for name in result["originalSources"]}:
            raise ValueError("The diagnostic changed original primp source or lock")
        if digest(project / "Cargo.lock") != result["probeDependencies"]["lockSha256"]:
            raise ValueError("The diagnostic changed its original dependency subset")
        executable = build / "aarch64-pc-windows-msvc/debug/consumer-arm-bindgen-probe.exe"
        for name, library in candidates:
            row = {"selection": name}
            result["probes"].append(row)
            if library is not None:
                if not library.is_file():
                    row["available"] = False
                    continue
                row.update(available=True, requestedLibrary=library_identity(library))
                if not row["requestedLibrary"]["nativeArm64"]:
                    continue
            selected = dict(env)
            if library is not None:
                selected["LIBCLANG_PATH"] = str(library)
            if name == "pinned-llvm21":
                selected.update(pinned)
            log = output / (name + ".log")
            try:
                run([executable, output / (name + "-bindings.rs")], env=selected, cwd=work,
                    log=log, timeout=60)
                fields = dict(line.split("=", 1) for line in log.read_text(encoding="utf-8").splitlines() if "=" in line)
                row.update(clangVersion=fields["clangVersion"], library=library_identity(Path(fields["library"])),
                           hasFields=fields["hasFields"] == "true", completed=True)
            except Exception as error:
                row.update(completed=False, error=str(error))
        result["probeCompleted"] = all(row.get("completed", not row.get("available", True)) for row in result["probes"])
        result["compatibleSelections"] = [row["selection"] for row in result["probes"] if row.get("hasFields")]
    except Exception as error:
        result["error"] = str(error)
        raise
    finally:
        try:
            shutil.rmtree(work)
            result["ownedWorkRemoved"] = not work.exists()
        except OSError as error:
            result.update(ownedWorkRemoved=False, cleanupError=str(error))
        finally:
            (output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if not result["probeCompleted"] or not result["ownedWorkRemoved"]:
        raise RuntimeError("Native binding probe did not complete; inspect retained original results")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(probe(args.output.resolve(), args.work.resolve())))
