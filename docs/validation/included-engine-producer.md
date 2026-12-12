# Producing included native engines

`scripts/build_sandbox_engines.py` builds one native Linux or macOS engine
prefix from `components/sandbox-engines.source.json`. The selection pins official
source archive hashes and sizes, and the QEMU-vendored Meson/pycotap build tools.
Application preparation uses the existing private-Python support downloader to
acquire and hash these fixed official archives; the compiler build stays offline.
Keep the original archives available as corresponding source alongside the
producer receipt.

For the pinned xorriso 1.5.8.pl02 archive, acquisition uses GNU's canonical
`https://ftp.gnu.org/gnu/xorriso/` endpoint instead of the rotating `ftpmirror`
redirector. The receipt retains both URLs and the unchanged selected size and
hash. TLS verification remains enabled, and a certificate failure is not retried
through an insecure connection. The original application's selection is unchanged.

The existing `consumer-host-candidates.yml` native job first checks the original
application wheel and compares its bounded engine selection byte for byte with
the producer selection. A mismatch stops before acquisition or compilation.
Historical applications without a selection and both Windows targets skip the
engine build. Each selected Linux or Mac target prepares one native prefix and
passes its paths to the ordinary candidate builder. The freeze job remains
source-only. Producer and application revisions can differ; matching checkout
names or versions is not a substitute for the original wheel binding.

Preparation adds `--application-distributions`, `--application-source` and
`--preparation-receipt` to the command below. It reuses hash-matched cached
archives and extracts missing roots with `tarfile.data_filter`, omitting only
the exact unused firmware link in the selection. Existing extracted roots are
never overwritten; the offline producer checks all their members before use.
Omitting those three arguments keeps the already-acquired, offline build path.

Use the existing prepared native compiler environment. The helper compares all
extracted source members with their original archive and rejects extra files.
The sole extraction omission is the exact QEMU firmware-build link recorded in
the selection. Do not alter the source trees. QEMU creates its own local build
Python setup using its vendored wheels, with downloads disabled. Other Meson
projects run that same vendored Meson without installing another environment.

```sh
python3 scripts/build_sandbox_engines.py \
  --target linux-aarch64 \
  --cache /owned/source-cache --sources /owned/extracted-sources \
  --work /owned/engine-build \
  --prefix /owned/payload/runtime/sandbox \
  --receipt /owned/engine-build-receipt.json
```

A Mac build additionally requires `--macos-deployment-target` with the product's
already qualified deployment floor. There is no default or automatic floor
increase. A native build on one architecture does not qualify another. Mac
workflow callers supply `macos_engine_deployment_target`; it is required only
when the original Mac application selects engines. The current native app and
Apple package require macOS 26.0. That is not a separate headless runtime
compatibility claim, and neither the runner OS nor the private Python's lower
interpreter minimum chooses the engine floor. The build records its explicit
deployment target and SDK.

Mac per-executable dependency audit and signing remain with the normal producer;
only QEMU receives the Hypervisor entitlement. Do not use an unsigned build as a
qualified consumer payload.

The build keeps default emulated devices, TCG, pixman, VNC, TPM and libfdt,
plus Linux KVM/seccomp or Mac HVF. Slirp, VMNet, GTK and SDL are absent. Optional
host packages cannot satisfy pkg-config dependencies. Libseccomp's release
contains its generated syscall table; when gperf is unavailable its supported
configure override is a failing command, so table regeneration fails rather
than fetching a new tool or generating different input.

The output has only `bin/qemu-system-<architecture>`, `bin/qemu-img`,
`bin/xorriso`, their measured private library closure, `share/qemu` firmware and
licenses/source references. Contained library links are copied as ordinary
files. Linux objects use `$ORIGIN`-relative loader paths and the existing ELF
audit rejects build-machine libraries. The SDK passes `-L share/qemu`. ARM
firmware includes `edk2-aarch64-code.fd` and `edk2-arm-vars.fd`. The upstream
firmware README discloses `edk2-stable202302` and `OpenSSL_1_1_1s`; this producer
does not rebuild or conceal that older firmware.

Use a Linux builder matching the declared ABI floor. The ELF receipt records
each required GLIBC symbol version; a successful newer-Linux build does not
qualify an older distribution. QEMU's two copied executables pass through the
pinned Meson's normal install-time loader-path fixup, removing only the exact
temporary library directory before the independent audit. Mac capture refuses
foreign absolute library inputs even if the selected prefix has the same name.

Commands, tool versions, source hashes, original logs and failures stay outside
the payload. The existing always-uploaded candidate artifact includes only the
finite preparation, build and attempt receipts; a failed command includes its
last 16 KiB of output. Archive caches, extracted sources and build trees are not
uploaded with the candidate. Archives remain in the producer cache; a hosted
runner's disposal is not long-term source retention. Preserve separately held
caches for reuse and corresponding-source delivery until their consumers release
them. Finite receipts are staged below the existing candidate artifact root, so
its original archive/member layout stays unchanged.
A corrected invocation can reuse completed, unchanged dependency
recipes and file hashes in the same owned build directory. Changed recipes or
outputs refuse reuse. Never overwrite an existing final prefix or receipt;
preserve a failed partial prefix for inspection before a correction.
QEMU checkpoints bind its two executables in the build directory as well as
installed dependency files. Earlier empty-output QEMU checkpoints cannot
authorize another build reuse and are never backfilled from current files.

The final receipt binds the selection, producer, source trees, commands, tools
and exact ordinary-file inventory. It is build evidence, not guest acceptance.
Before integration, run the existing native dependency audit and relocate the
prefix to verify version, image and ISO operations without build-tree loader
paths. The normal Sandbox owner separately qualifies its actual native guest
journey, retention and cleanup. Remove owned build intermediates only after all
consumers release them; preserve finite receipts and recoverable source.
