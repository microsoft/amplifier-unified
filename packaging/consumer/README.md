# Complete host payload build inputs

## Native build matrix

`.github/workflows/consumer-host-candidates.yml` consumes the **original**
`release-distributions` and `host-source-resolution` artifacts from the ordinary
application build. A reusable invocation supplies its exact stamped `source`;
a manual invocation can also supply the producing `application_run_id`. With
no prior run, candidate preparation invokes the normal dependency qualifier,
client verifier, source-stamp owner, wheel builder and distribution verifier.
This creates a private candidate without publishing or changing an installed
host. An artifact-reuse invocation never rebuilds or relabels the selected wheel. It can be invoked from the normal release after its preparation
job once native qualification is ready to become a required gate.

The first job collects the real Work profile once and freezes every authored
source selector to its observed commit. It also resolves the ordinary worker
declaration, including its Git-only provider modules, and shares that complete
runtime lock. The host's development lock alone does not contain every worker
module. Native macOS ARM64/Intel, Windows
ARM64/x64 and Linux ARM64/x64 jobs use that same frozen receipt. Unknown authored
selectors fail before resolution instead of silently following another branch
head. Linux payloads are also the WSL payload inputs; a Linux archive build does
not establish WSL service, Windows companion or browser-trust acceptance.

`scripts/build_consumer_candidate.py` coordinates the existing build owners. It
checks the app source stamp and the qualified host graph, prepares one isolated
collector, materializes native wheels, builds the private interpreter and seals
the canonical archive. The artifacts retain exact producer inputs, native lock,
wheel acquisition receipts and archive hashes. Windows x64 additionally invokes
the existing `build-packaged` native producer; its current ARM64 native setup
wrapper is not implemented, so ARM64 produces a host archive only.

The ARM64 Windows producer builds its missing crypto prerequisite from the
exact vcpkg commit declared in `prepare_consumer_native_prerequisites.py` and
the maintained `arm64-windows-static-md` triplet. The task-owned install tree
stays on the release runner. Before sealing, the producer verifies ARM64 static
COFF libraries, binds their hashes and source identity, and includes the OpenSSL
license notice. This is a native build input; it does not add a compiler,
package manager, or download operation to consumer installation. A successful
build is still required before that target is qualified.

Mac runtime files are signed **before** immutable inventory and archive sealing.
`--mac-signing-identity` names the identity already available to the native build
owner; `-` means explicit ad-hoc candidate signing. `consumer_codesign.py` signs
only the private Python tree, preserves source snapshots, updates transformed
wheel RECORD entries and records original/signed hashes. Original wheel hashes
remain in the build inputs. The Python executable permits user-installed native
modules and callback-generated code so the normal extension path stays usable.
The candidate workflow uses ad-hoc signing and makes no Developer ID,
notarization, browser-trust or native first-chat claim. Full native composition
must sign/notarize its outer app separately without rewriting the sealed host
ZIP. First-chat, install/update/rollback and networking evidence remain separate
qualification receipts, not flags inferred from a successful build.

The Linux matrix invokes `tests/fixtures/consumer_first_chat.py` with the built
payload's private interpreter inside a new kernel network namespace containing
only loopback. It creates a real Work session and worker, loads the standard
OpenAI provider, completes one turn against a synthetic loopback inference
server, waits for worker shutdown, and rechecks the complete payload inventory.
Its result explicitly identifies synthetic inference; it is dependency and
worker-path acceptance, not live-provider behavior. The macOS lane runs the same
worker fixture under a loopback-only Seatbelt policy and requires explicit OS
denial of external IPv4/IPv6 TCP and UDP. Windows exercises the existing native
installation and scheduled-host fixture with program-scoped external firewall
rules. These are separate receipts: they do not imply Windows first chat,
browser trust or WSL integration acceptance.

The retained Windows acceptance workflow can select an earlier exact payload.
It exercises real launcher rollback after an injected readiness failure, then
lets the running host and its actual scheduled helper refresh the complete
payload. Active per-program firewall rules cover every shipped executable in
both generations and every new launcher destination before execution. The
fixture supplies a local update confirmation only after authenticated readiness;
the host creates its own refresh request and exact-run hold. The receipt records
automatic settlement, same-port readiness, helper retirement and final firewall
verification. This is separate from the legacy 18-case automatic-launcher suite,
which uses registry access and is not an offline consumer qualification.

The Mac policy also permits local Unix-domain IPC, which Foundation uses for
same-user session ownership handoff. A bind/connect/request/reply preflight runs
under the same policy. Permitting that local transport does not relax the four
external IP denial probes required by the actual Work fixture.

`tests/fixtures/consumer_installed_lifecycle.py` accepts two exact archives and
their source/version/digest selections. In a fresh loopback-only Linux namespace,
it installs the earlier package, verifies repeat setup, stages the newer package
through the ordinary updater, and injects one readiness failure after promotion.
It requires rollback to restore the earlier package and reopen work admission.
It also verifies that the stable launcher follows a qualified newer generation.
Local archive delivery and generation selection do not qualify public update
discovery or an operating-system service restart.

`tests/fixtures/consumer_systemd_install.py` separately exercises the actual
installed service: authenticated IPv4/IPv6 HTTPS readiness, repeat setup without
a process restart, ordinary restart with the same TLS identity, and the immutable
payload inventory afterward. Run it only in a disposable account whose user
service manager already has a separate loopback-only network namespace. Its
resource receipt binds the account, home and namespace; it refuses root or a
shared host namespace. The fixture stops its service and retains finite evidence;
the caller then removes its owned service, account, manager override and payloads.

## One archive for standalone and full native downloads

Native candidate builds are manual or reusable workflow calls. Select one target
while correcting a native failure, or `all` for complete qualification. The
original failed run and its exact receipts remain evidence; another platform’s
unchanged passing artifact does not need a diagnostic rebuild.

Linux jobs additionally compose an executable `.run` installer using
`package_consumer_linux.py`. It carries the unchanged canonical host ZIP and
the bare pinned private Python as its extraction bootstrap, without a duplicate
unpacked host graph. POSIX shell, GNU tar and coreutils are required; system
Python, Git, uv, compilers and Python package downloads are not. It runs as the
actual account and calls the ordinary `consumer_setup` entry, including existing
service ownership, qualification and authenticated readiness. It refuses root.
`--headless` suppresses browser/shortcut creation; `--foreground` uses the
installed launcher in the current terminal without service registration;
`--no-start` prepares only. It never enables systemd, WSL or networking features.

Desktop setup adds a per-user shortcut that opens the stable installed command.
It preserves an edited shortcut, and exports only the host’s public CA into a
local HTML setup guide with its fingerprint. Browser trust stays unverified and
no system trust store is changed. A Linux browser must accept that identity (or
an eligible public Tailscale certificate) before PWA readiness can be claimed.
`consumer_systemd_install.py --installer PATH` exercises the actual self-extracting
entry for first and repeat setup while retaining the service/TLS/cleanup checks.

After the native payload is signed where required and its inventory is final,
`scripts/package_consumer_archive.py --host /build/host-payload --output
/build/host-release --target TARGET --manifest-sha256 DIGEST` seals it once.
It emits `amplifier-unified-VERSION-TARGET.zip`, the exact manifest bytes as
`amplifier-unified-VERSION-TARGET.manifest.json`, and checksum entries for both.
The ordinary publisher must include both entries in its combined `SHA256SUMS`;
this build step does not publish or claim a signed installer.

Desktop composition takes that original ZIP through `--host-archive`, with its
selected `--host-archive-sha256` and `--host-manifest-sha256`. It embeds the same
bytes as `host.zip`; it does not regenerate a second host archive. The signed
native container also carries `delivery.json` and the exact `host.manifest.json`
beside it for first-run setup. A native updater and a standalone installation
therefore select the same host payload and recorded dependency closure.

The native-composition workflow packages the complete Windows client through
the selected Windows companion's `scripts/package-installer.py`. Its current-user
setup installs the client and shortcut; first launch retains the local-host or
remote-host choice. The original host Setup.exe and host.zip remain unchanged.
The companion's native fixture verifies installation, repeat installation and
uninstall with saved client state preserved. It does not establish a two-release
upgrade, host setup UI, certificate confirmation or browser pairing. Companion
uninstall leaves the separately managed host and its data intact.

Mac standalone setup uses the native owner's `Amplifier Host Setup.app` template
and `--kind host-setup`; the full package uses its regular app template. Both
reuse the same host archive. Windows full composition additionally requires
`--windows-setup` pointing to the exact `build-packaged` outputs. The compositor
calls the canonical native producer's verifier, then embeds unchanged setup
bytes as `support/host/Setup.exe` alongside `host.zip`, with a bounded
`setup.json` selection. Source/version, both host digests, producer qualification
and executable checksum must agree. A Windows host ZIP alone is not a full
native installer; the current setup producer supports x64.

The archive checks exercise consumer extraction against the completed ZIP,
including member inventory, hashes and modes. Desktop composition qualifies the
copied ZIP, then removes its temporary extraction. Source fixtures establish this
artifact continuity, not native setup, signing or browser trust acceptance.

## Native setup handoff

The packaged module `amplifier_web.consumer_setup` is a structured setup entry
for POSIX native installers and headless Linux/WSL setup. Run it with the selected
payload's private Python (`-B -I -m amplifier_web.consumer_setup --request FILE`).
The bounded JSON request contains `schemaVersion: 1`, absolute `archive` and
`destination` paths, `version`, exact `revision`, `target`, and the release-selected
`delivery` (`url`, archive `sha256`, `manifestSha256`, `target`). Optional `startup`
defaults to true and `port` to 8941. The enclosing signed native installer or
normal release selection authenticates these inputs; writing a request file does
not establish publisher authenticity.

Setup calls the existing complete-payload installer, then enters its verified
stable launcher to register the ordinary systemd user service or macOS launch
agent. It never selects an older command from PATH, replaces another service,
or restarts a matching running service. The result separates file installation,
service registration, and authenticated HTTPS readiness. A registered process
without matching authenticated health is not reported ready. Repeated setup
retains the original network identity and leaves package upgrades to the normal
application updater.

`startup: false` prepares a foreground/headless installation without service
registration. If a Linux or WSL account has no usable systemd user manager, setup
returns `background-unavailable` and the installed foreground command; it does
not silently enable systemd or introduce another supervisor. WSL configuration,
native browser trust, and native installer UI remain separate acceptance work.
Windows retains the existing native bootstrap, `windows_consumer`, and Task
Scheduler owners; this POSIX handoff does not qualify or replace Windows setup.

## Reproducible source and wheel acquisition

The maintained build-only path is `scripts/collect_consumer_inputs.py` followed
by `scripts/materialize_consumer_inputs.py`. Run each target on its native OS and
architecture with Python 3.13. Build acquisition may contact GitHub and package
indexes; installed consumers do not perform this acquisition.

1. In a disposable build interpreter containing the exact stamped application
   wheel and ordinary runtime dependencies, run the collector. It calls the
   existing Foundation collect-only preparation for the selected built-in
   profile. It does not create a conversation, start the host, or install its
   collected dependencies. The first qualified profile is `work` with the
   standard OpenAI provider; other profiles still require their own acceptance.
2. Generate an explicit build project from that collection and an existing
   accepted `uv.lock`. Profile source choices take precedence over the seed
   lock; the runtime's remaining Git sources must have matching repository and
   package identities in that lock. `--bootstrap` names the exact distributions
   already included by the selected private Python archive (currently
   `pip==26.3`); they must also appear in the final wheel inventory.
3. Materialize the project. `--resolve` explicitly permits a new build-time lock
   resolution; omit it to require the existing lock unchanged. Ordinary uv
   prepares a disposable build environment from that lock. Registry inputs use
   native prebuilt wheels with matching SHA256 values when available. A missing
   native wheel is built on the release runner from the lock's exact source
   archive, recording its SHA256 and the resulting wheel's SHA256. Core stays
   wheel-only. Native build prerequisites belong to the release runner; consumer
   devices need no compiler or source build. Git packages build from clean
   exports of exact commits.
   macOS payloads additionally inspect native loader commands before signing:
   imports must use macOS system libraries or relocatable files inside the
   payload. A build-runner Homebrew library is not an accepted consumer runtime
   dependency. Optional runtime-discovered libraries still need native feature
   acceptance; the load-command audit does not claim that coverage.
   Reusable `--wheel-cache` content is copied only after its hash matches the
   selected lock. No consumer or shared application environment is changed.

```sh
/build/python/bin/python -B -I scripts/collect_consumer_inputs.py collect \
  --app-wheel /build/app/amplifier_unified-VERSION-py3-none-any.whl \
  --source FULL_APP_COMMIT --target linux-aarch64 \
  --profile work --output /build/collection
python scripts/collect_consumer_inputs.py project \
  --collection /build/collection/collection.json --seed-lock uv.lock \
  --bootstrap pip==26.3 --output /build/closure
python scripts/materialize_consumer_inputs.py \
  --project /build/closure --output /build/inputs --resolve
```

The collector records the **actual authored selector** and its resolved commit,
including authored URLs without a ref. It never manufactures an unversioned
alias from `@main`. An explicitly selected upstream candidate can be supplied
with `--source-overrides FILE`, a JSON list of `{uri, revision, reason}` records.
Only observed selectors may be overridden; an authored immutable commit cannot
be replaced. These records remain in the acquisition receipt and do not imply
that a candidate is merged, published, or approved for production.

The materializer emits `wheelhouse/`, `runtime-roots.txt`,
`source-bindings.json`, and `runtime-sources.json` for the existing host builder,
plus the resolved `uv.lock` and collection/acquisition hashes. Keep those receipts
with release evidence. A completed materialization is not first-chat acceptance:
run the sealed payload with package access blocked and record the actual provider,
OS, target, and any synthetic inference separately. Signed native installers and
published release eligibility remain the existing release owners' responsibility.

## Building the complete payload

`scripts/package_consumer_host.py` builds the native host payload consumed by the
standalone installer and full desktop packaging. It runs on the matching native
OS and architecture. WSL uses its Linux architecture's payload; WSL startup and
Windows browser/certificate integration require their own acceptance.

This is release tooling, not a consumer bootstrapper. Consumers never run uv,
resolve package dependencies, or fetch Python while installing this payload.
The only build-time download this script performs is the exact private Python
archive selected by the vendored Constellation helper. All application and
worker inputs must already be materialized as wheels.

Example (paths are build artifacts):

```sh
python scripts/package_consumer_host.py \
  --app-wheel /build/wheels/amplifier_unified-0.134.0-py3-none-any.whl \
  --wheelhouse /build/wheels \
  --runtime-requirements /build/runtime-roots.txt \
  --source-bindings /build/source-bindings.json \
  --source FULL_APP_COMMIT \
  --target linux-aarch64 \
  --cache /build/python-cache \
  --output /build/host-payload
```

The release builder requires Python 3.13+, `packaging`, and uv. It does not use
the developer's virtual environment as the packaged interpreter. The output
directory must be new. Temporary inputs and failed output stages are removed;
the explicitly selected download cache remains reusable.

The captured application wheel must contain its normal
`amplifier_web/release-source.json` stamp naming `microsoft/amplifier-unified`,
the wheel version, and the exact `--source` revision. The builder checks all
three before preparing Python. This establishes matching source facts, not
publisher authenticity or official release eligibility.

## Dependency closure and source provenance

`runtime-roots.txt` contains one named requirement per line. It must include
every package named by `amplifier_web/runtime_deps/pyproject.toml`; the builder
checks that manifest's constraints as well as the supplied roots. Extras and
platform markers are included in recursive dependency validation. The wheelhouse
selects one exact wheel per distribution, including transitive dependencies.
Incomplete graphs, incompatible versions, unsupported extras and wrong native
wheel platforms fail. The complete graph is installed using uv with `--offline`,
`--no-index`, `--no-build`, and `--no-deps`, followed by `uv pip check`. No VCS
resolver or build backend runs at this stage.

Unified and its modules contain direct source references in wheel metadata.
Those references are not silently removed or rewritten. Every active direct
reference requires a build-owned source binding:

```json
{
  "git+https://github.com/microsoft/amplifier-foundation@main": {
    "wheel_sha256": "SHA256_OF_THE_SELECTED_FOUNDATION_WHEEL",
    "resolved_commit": "FULL_FOUNDATION_COMMIT"
  }
}
```

The preceding wheel build must produce this receipt from its actual source and
wheel output. The packager checks its shape, selected wheel hash, package name
and any immutable commit already authored in the requirement; it cannot infer
source provenance from arbitrary wheel bytes. A moving branch is resolved by
that earlier build, never by the consumer installer. Keep this receipt with the
normal release source/build evidence. Inputs containing URL credentials or
queries are refused.

## Payload format

`bundle.json` identifies schema version 1, product `amplifier-unified`, application
version/source, native target, and relative private Python path. `files` contains
every payload file except the manifest, with relative path, SHA256, byte size and
portable mode. `build_inputs` preserves Python provenance, exact wheel selections
and used source bindings. `runtime_roots` records the requested worker selection.
`features` explicitly records optional capabilities from the ordinary host
catalog; it defaults to `[]`. Use repeated `--feature` arguments to select them,
and include their complete dependencies and runtime assets. A dependency such
as Playwright appearing transitively does not select or qualify managed-browser
support. The normal update qualification still checks each selected capability.
The manifest is validated by `amplifier_web.consumer_bundles`, also used for
installation staging. Release delivery must authenticate the manifest digest;
an inventory alone does not establish publisher authenticity.

Python files are beneath `python/`; the entrypoint is `python/bin/python3.13` on
POSIX or `python/python.exe` on Windows. Payload contents are regular files,
without links. Launchers should invoke the private interpreter and application
modules. Package-manager-generated command scripts may contain build-time
absolute paths; these are not the stable consumer launcher or CLI installation.

## Shared Python support

`python/` is vendored unchanged from Constellation's `packaging/python` at commit
`3935c23acc980b14a21231acd80726ef25a5a44c`. `python-source.json` records the exact
source and every vendored file digest. The builder checks those bytes before
using them. The canonical lock chooses CPython 3.13.18 with platform archive
checksums and distributor notices. Changes belong upstream first and are then
selected explicitly here. The resulting payload keeps its Python notices.

## Evidence boundary

Prepared consumer hosts publish their existing installation name through bundled
Zeroconf after their HTTPS listeners attach. Publication refreshes current
interface addresses, withdraws disappeared routes, and retries when networking
returns; it does not configure an interface, firewall, OS resolver or daemon.
The existing LinkStore identity and certificate remain unchanged. Ordinary
nonconsumer installations do not acquire this publication policy. LAN discovery
is a reachability hint, not peer permission or browser trust. A `.local` name
does not supply DNS across a remote Tailscale connection.

`tests/fixtures/consumer_lan_namespace.py` qualifies actual multicast queries and
verified HTTPS over two synthetic interfaces, IPv4/IPv6, an address replacement,
complete disappearance and IPv6-only return, retaining the same certificate. Run
it with the packaged interpreter only in an owned DTU's fresh `unshare -n`
namespace; it refuses the DTU's normal network or existing nonloopback devices.
The result records whether the module came from the package or an explicit
source candidate. This is network-mechanism evidence, not native browser/PWA or
tailnet acceptance. IPv6 link-local-only and multicast-isolated networks remain
outside that qualified path.

The focused tests exercise real offline installation of fixture wheels, closure
errors, source binding and payload inventory. They do not qualify a real Unified
release or first model turn. A complete runtime graph being present does not by
itself connect Foundation's dynamic bundle/source preparation to the packaged
runtime. Normal first-chat/profile preparation, component updates, provider
selection, auxiliary executables, portable launchers, fresh install, app update
and rollback must also be tested with registry access unavailable. Publishing a
host-only dependency graph is insufficient. Full runtime use must consume these
packaged selections rather than independently resolving source dependencies.

## Packaged source preparation

`--runtime-sources selection.json` includes the Foundation bundle/module source
closure alongside the wheels. Each source entry declares `uri` (the authored
HTTPS Git repository and optional ref without a subdirectory), `revision` (exact commit),
`checkout` (an already acquired clean checkout, relative to the selection file
or absolute), and `packages` (`path` relative to the repository, `.` for its root,
and explicit `extras`). The selection also declares `schema_version: 1` and
`profiles`, the named offered profiles intended for this build. For example:

```json
{
  "schema_version": 1,
  "profiles": ["work"],
  "sources": [{
    "uri": "git+https://github.com/microsoft/amplifier-foundation@main",
    "revision": "<exact 40-character commit>",
    "checkout": "inputs/amplifier-foundation",
    "packages": [{"path": ".", "extras": []}]
  }]
}
```

This example is only one input, not the complete Work graph. Every selected
Python source package also needs an exact source-to-wheel binding, keyed by its
URI plus `#subdirectory=...` when applicable. The builder checks the committed
file bytes, checkout identity, source dependency declarations, and installed
wheel selection. It exports no Git metadata, application state or credentials.
Sources with unmaterialized submodules, links, or export substitutions are
refused rather than silently omitted. Acquisition and wheel building happen
before this step; snapshot capture itself never fetches or installs anything.
An authored URL without a ref needs its own explicit source-to-commit binding
captured during build preparation. A bound `@main` URL does not implicitly admit
the unversioned spelling, and the consumer never resolves a default branch.

The result adds `runtime/sources.json` and a `runtime` descriptor to the host
manifest. The installation lifecycle selects the manifest digest and launches
the private interpreter. `consumer_runtime.load_runtime` verifies that selection
and supplies the worker's launch environment. `runtime_preparation` enters
Foundation's existing `source_resolution_policy` and dependency installation
policy for the worker lifetime. Source requests retain their authored identities
but resolve to verified included files. Async children inherit the policy;
unknown sources fail before any Git, HTTP, or package-manager fallback. Custom
extension preparation uses the existing separate runtime workflow.

The profile list is intended scope, not a qualification receipt. Foundation
registry/activation/child-policy tests now cover the mechanism, but a release
still needs the real Work graph, first-turn, update and rollback checks with
dependency network access disabled. A bundle built without `--runtime-sources`
cannot be selected as a packaged first-chat runtime.
