# Complete host payload build inputs

## One archive for standalone and full native downloads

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
