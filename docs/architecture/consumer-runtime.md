# Runtime updates for an existing complete installation

An existing POSIX installation can select a complete application payload through
the ordinary [update owner](../UPDATES.md). Its native installer remains the owner
of the completed installation record, stable bootstrap and launcher. The runtime
reads those records; it does not repeat setup or adoption. This boundary supports
an upgrade from an already installed bootstrap without moving the person's data.

[`consumer_installation`](../../amplifier_web/consumer_installation.py) verifies
the completed record, exact launcher bytes, bootstrap identity and initial
qualification. When the installation uses external home, shared, ownership or
workspace folders, their saved adoption identity must still match. A changed or
incomplete binding stops the operation. The existing data roots, TLS identity,
history, queued input and Stop state remain with their current owners.

The selected release binds the archive and manifest digests, application version,
source revision and platform. [`consumer_bundles`](../../amplifier_web/consumer_bundles.py)
checks the full inventory before staging. [`consumer_runtime`](../../amplifier_web/consumer_runtime.py)
binds each packaged source to its exact commit and its selected Python packages.
Foundation's version-2 source policy distinguishes verified content from package
activation. Reading a behavior from a repository that also ships a CLI does not
require that unrelated CLI's wheel. Actual modules and bundle roots containing
declared modules still require their selected wheels before activation, including
cached and prepared paths with dependency installation disabled. Both purposes
verify the same source identity, containment and immutable file inventory; neither
admits an unshipped executable source or falls back to fetching or building it. The private
interpreter and source policy prepare included profiles without fetching sources,
building packages or installing dependencies. Incomplete or changed payloads fail
closed; they do not trigger a replacement download during worker preparation.
Manifest coverage alone does not establish that a profile has passed a real chat.

The [managed-device direction](../UPDATES.md#independent-application-and-component-updates)
extends this boundary to explicitly declared supported configurations. Custom
executable source choices and module-source edits are eligible only when the
verified payload captures their exact declarations and complete dependencies.
Provider model settings alone do not require another dependency environment.
A complete ZIP or composed channel release selects that verified environment for
new workers even when an old component pointer remains. It neither changes that
pointer nor switches an existing worker. Custom content does not select an older
provider environment. Native composition captures selected local content or Git
content resolved by the ordinary shared source store into a private per-chat
snapshot. A missing selected Git source or transitive include may be acquired by
that store; this is content acquisition, not executable dependency installation
or package building. Each binding records its original selector/location, owner
and content digest. It is
not added to the payload's package sources or to Python import paths. Transitive
includes and namespaces retain native composition; configuration-only module
overrides retain their composed executable source. Discovery is not executable
qualification: normal worker preparation and lazy/child package admission still
require exact base coverage. Uncovered non-provider executables refuse that chat,
never fall through to the older graph or online preparation. When native provider
isolation is supported, an uncovered connection instead retains its exact
unavailable-account outcome during preparation. Selecting that account still
refuses; an explicitly selected healthy account can start without changing the
saved connections or installing dependencies. Missing compatible delivery is an
explicit unavailable outcome in source details, not proof that the retained graph
is current. With no offered replacement or failed operation, that delivery limit
does not require a configuration change or an attention badge. Current status
still verifies the installed graph and preserves actual failures and unfinished
effects independently.
For complete-ZIP installations this is a deliberate compatibility change:
unsupported custom executables can refuse a fresh chat instead of using an older
component environment. Exact source choices and pins remain unchanged.
Content-only extensions use the same capture path in both formats; neither
selection nor content discovery admits unused executable declarations.
Retained executions keep their original interpreter, lock and installed
graph and runs with dependency installation disabled and without packaged-source
flags. The packaged policy-version requirement applies only to a selected complete
payload; it does not require rebuilding an otherwise qualified private environment.
A paused execution always remounts its recorded generation and receipts;
missing or changed receipts refuse resumption rather than selecting another graph.
Packaged continuations additionally bind their own session's captured content.
Captures remain with that session's durable data; this path does not prune them
or borrow another chat's capture. A fresh worker recaptures explicit source
edits; a saved continuation uses its original snapshot. Repeated admissions still
scan bounded metadata witnesses, but rehash content only when those witnesses
change. Namespace/context and configured skill paths use the captured view;
ordinary user/workspace instruction files keep their existing dynamic owner.
Optional features come from the selected payload's declaration.

Even with an older independent component generation, update inventory recognizes
the verified serving payload as the included profiles' existing environment.
Its base inventory is independent of extension readiness and uses the
installation-bound, cached payload reader; a manifest's presence or the legacy
setup health record alone is insufficient. Complete ZIPs and composed channel
releases keep their recorded source identities without local component preparation.
In both formats, covered components report
the captured installed package/source versions, not the versions loaded by every
existing worker, and do not independently query registries or
moving branches. Uncovered packaged choices retain their authored sources, pins
and local changes without online component preparation. Smart Tools retain their
separate update rules. Nonpackaged installations retain the ordinary resolver.
The selected payload digest invalidates the existing
inventory index even when only the runtime changes. Inventory neither rewrites
prior failure evidence nor authorizes preparation, and source admission still
verifies bytes when a chat loads them. Cold payload verification runs outside the
host event loop; repeated inventory reads reuse the bounded verification cache.
An unrelated component promotion does not retire a packaged worker in either
format; normal configuration revision and per-chat source/configuration checks
still do. The existing worker witness and inventory fields retain their names.
Complete-ZIP environment rows use the actual manifest digest, not an invented
`runtimeInputSha256`. A composition marker is optional only for a complete ZIP;
when present it must validate at the verified-runtime reader. Claimed but invalid
packages cannot borrow legacy generation/setup health or fall back to old code.

[`consumer_updates`](../../amplifier_web/consumer_updates.py) qualifies a candidate's
installed package, worker imports and exact component graph. Staging publishes no
active pointer. [`application_generations`](../../amplifier_web/application_generations.py)
owns promotion and launcher handoff; the existing updater owns idle admission,
restart and failure recovery. A failed replacement restores only the verified
previous target and retains the failure outcome. Returning to a legacy generation
clears inherited consumer selection. Subprocess probes and packaged workers use
`-B` to avoid writing bytecode into the immutable payload.

The source regressions run in the existing Linux job of
[`update-states.yml`](../../.github/workflows/update-states.yml). They cover payload
validation, installed-record readback, worker selection, handoff and update
recovery with synthetic state. They do not establish a live macOS upgrade. That
requires the exact retained bootstrap and newly built payload, with observed
service health, served assets, worker behavior and preserved installation identity.
Native acceptance remains attached to the exact produced payload.

## One application and reusable platform runtimes

The online installer and updater may select an immutable composition recipe:
`schemaVersion: 1`, `kind: "amplifier-release"`, application `version` and
`revision`, `target`, positive per-target `sequence`, and `application`, `runtime`
and `manifest` assets. Each asset has its exact official GitHub release URL,
SHA-256 and byte size. The sequence distinguishes a newly qualified runtime for
the same app version. Selection and promotion belong to the release-channel
owner; a recipe or checksum alone grants no publication or installation authority.

`scripts/package_consumer_composition.py application` makes the common application
ZIP once from the original universal wheel. All platforms use those exact bytes.
Its installed metadata retains the captured wheel identity and source stamp.
The existing module launchers remain the entry points; generated wheel console
shims are not another application distribution. Native code belongs to the
platform runtime and cannot enter this pure application archive.

The `runtime` command splits an already verified native payload after signing.
It removes the app's own installed files and retains private Python, dependencies,
source snapshots, licenses and native signatures unchanged. Its closure binds
Python/support inputs, selected packages and sources, optional features, native
inputs and the app's dependency declarations. A different declaration requires
another qualified runtime. A retained dependency that refers back to the app
additionally binds the original app version. Custom source choices retain their
configuration owner and require exact captured coverage before selecting a
prebuilt environment. Existing local generation receipts are not portable
runtime packages and cannot be copied into a release as qualification evidence.

The `manifest` command selects a complete inventory from that app and an exact
runtime closure. `compose` checks all selected artifacts, refuses overlapping
paths, and creates the existing single payload layout. There is no import overlay,
dependency resolver or running service. The normal full inventory, source graph,
worker qualification, safe activation and rollback checks still follow. Native
files are never rewritten by composition; their original signing evidence remains
required. Common app changes can reuse a matching runtime without another native
materialization or signing run.

The canonical release verifier creates `amplifier-application-X.Y.Z.zip` beside
the original wheel once. Its package qualification receipt and `SHA256SUMS` cover
the exact archive. Repeated verification checks it against the original wheel and
keeps its captured installation metadata; publishing never regenerates it for
another machine. The native candidate freezes this common archive's hash and size
with the original source inputs, passes it to the existing host packager, and
retains `composition/inputs.json` plus the runtime ZIP in its original artifact.
This extraction does not add a native build. An ad-hoc Mac candidate is still not a
signed public runtime: the signing owner verifies the split against the final
Developer ID payload and notarization receipts, preserving its exact signatures.

The ordinary publisher uses `release.py publish-assets` for a composition-capable
selected source. It publishes the immutable application files without moving
GitHub's latest marker or advertising the app to old updaters. Calling the older
`publish` command on that source has the same effect. `publish-platform` can append
verified platform files but cannot bypass this separation. Historical selected
sources retain their original publisher behavior.

Explicit `release.py advertise` is the transition to old-reader discovery. The
existing native delivery verifier must first accept complete, legacy-form payloads
for every declared target. The public Recommended catalog must cover every target
at this app version or later, with exact immutable source and available asset
sizes/digests. The check captures one catalog and uses public GitHub metadata,
reusing earlier package smoke instead of downloading unchanged large runtimes.
It then invokes the existing advertisement owner, which verifies all public files
before adding discovery entries. It uploads no application or runtime package.
This does not itself replace an installed stable launcher: the app's canonical
installation/transition checks still determine whether composed updates can run.

The durable delivery is `{kind: "composed", recipe, target, manifestSha256}`;
`manifestSha256` is the recipe's complete manifest hash, never a fabricated ZIP
hash. `consumer_updates.stage_payload` consumes the downloaded `application.zip`,
`runtime.zip` and `manifest.json` and feeds ordinary preparation and repair.
Historical complete-ZIP receipts retain their original reader and meaning.

Windows Setup consumes the same canonical complete ZIP and manifest. Its packaged
path expands the selected interpreter, host and Work sources without a package
registry resolver. The existing private uv/Git helpers, service owner, shortcuts,
application generations and rollback remain the owners of their existing roles.
GitHub delivery is still required unless the exact archive is supplied beside Setup.
Packaged Windows launchers set uv/pip no-index policy; this does not block provider
traffic or prove operating-system-wide network denial. Unsupported configured
dependencies cannot silently fall back to PyPI.

For an earlier **Setup-owned** Windows installation, Setup asks the person to use
Stop Amplifier first. The handoff verifies the original receipt, qualification,
task/native process identity and stable bootstrap. It qualifies the new sealed
payload and, when present, reopens the exact retained conversation interpreter
offline before changing the task. The existing installation mutex, app-pointer
lock and launcher-refresh journal bind a recoverable transition to the same data
folder. The component pointer, configured sources, chats, Stop state, TLS, ports
and credentials are never replaced. A missing/unready retained worker refuses the
handoff; it does not clear a component generation to select the default Work graph.
Original program files and task/receipt bytes remain for failure recovery. Recovery
requires the exact original Setup selection and a stopped matching task, and does
not automatically retry the upgrade or start a chat. Recognized script-installed
services use the separate [same-system adoption path](../design/consumer-installation.md),
which retains their external data roots and validates the original service owner.
Arbitrary unbound uv folders are not installation discovery inputs.

Release acceptance must include an actual native legacy Setup installation with a
retained component generation/custom source choice, offline startup after handoff,
and rollback/state preservation. A fresh sealed first-chat check alone is not that
proof. The unsigned preview remains distinct from signed Windows public acceptance.


## Release the original update payload

The ordinary publisher owns each immutable application release. With
`tool.amplifier.release.native_delivery = true`, the default complete-release
policy requires every declared `native_targets` payload before publication.
Older installed updaters select GitHub's latest release and require the canonical
ZIP and manifest digests in its initial `SHA256SUMS`. Keep that complete path until
the compatibility release described below is published.

Dispatch `release.yml` at the exact accepted source with `prepare_only: true` to
produce the original `release-distributions` and `host-source-resolution` artifacts.
This path runs ordinary package, frontend and runtime checks but creates no release
or tag. The native producer takes those original artifacts, freezes its Work/source
inputs once, and builds and signs the final update ZIP. Producer code may have its
own exact source; its `producer-inputs.json` must bind the packaged application's
source, original wheel, host graph, worker declaration, frozen sources and seed lock.
The signing owner must retain final-archive notarization and its actual network-blocked
first-chat result. These facts are distinct from the publisher's broader runtime suite.

The final `release.yml` dispatch supplies `consumer_selection` with `schemaVersion: 1`,
`kind: "runtime-update"`, application `version` and `source`, an `application`
`{runId, source, attempt}`, and `hosts` rows `{target, host, signedHost}`. The latter
run selections have the same three identity fields. The update handoff consumes
only successful allowlisted original artifacts; it does not build or sign anything.
The Mac `signedHost` is from `signed-host-candidate.yml`, not a fresh setup producer.

Windows producers default to `windows_installed_acceptance: true`. Selecting
`false` separates packaging from the later scheduled-host and classic-installation
checks. The producer still requires the complete graph/import probe, exact compiler
and Setup bytes, clean Defender scan, and an actual Work worker under the existing
per-payload firewall rules. That worker uses synthetic loopback inference; its owned
processes must settle and its firewall rules must be removed before success. The
artifact records installed acceptance as not requested. It does not claim installed,
GUI or live-provider acceptance, and the handoff still refuses a failed original run.
Later installation checks reuse the unchanged artifact; they do not rebuild it.

To deliver a Mac installer as well, add an optional `setup` to that host row:
`{"runId":"…","source":"<Mac commit>","attempt":1,"composerSource":"<Unified commit>"}`.
It selects a successful original `host-setup-candidate.yml` run, or its
`full-candidate.yml` wrapper, and the `amplifier-unified-host-setup-<target>` artifact.
The same publisher includes its unchanged versioned Setup ZIP and DMG with the
original candidate and notary records. It checks the native/composer identities
and the exact signed runtime inside the ZIP. Recovery-only packages cannot serve
as Setup. Omitting `setup` preserves runtime-only delivery for existing installs.

Apple submission hashes precede stapling; they are retained as submission proof,
while the successful producer's candidate record binds the final ZIP/DMG bytes.
The producer's `nativeInstallerInteractionTested` scope stays explicit in the
delivery record. A signed package is not evidence of a fresh or existing-home GUI
installation; the installation owner supplies that acceptance separately.

Preparation reuses the exact original wheel, source archive and host-resolution
files; it installs and verifies those recorded host dependencies without refreshing
them. These same recorded selections constrain shared dependencies in the runtime
qualification and Windows installation without adding Linux-only packages there.
Runtime-only dependencies retain their separately recorded graph. After the ordinary
three-file package receipt is verified, the release job
adds the signed original payload and its finite input/signing evidence. The normal
publisher revalidates that handoff and appends native hashes after recreating the
package checksum base, before any tag or publication mutation. The existing Windows
consumer path and previous-updater package checks remain in the same workflow.

The maintained native builder also qualifies the complete installed graph. It
compares the private interpreter's package/import probe and observed identities
with the final resolver lock, materializer wheel receipts and sealed wheel
inventory, including every Work-only module. This is independent of the smaller
ordinary host and runtime test environments. Shared Git commits must still agree;
absent rows and editable runtime rows without Git identity are recorded as such,
not counted as tests of those commits. The publisher retains and rechecks the
original lock, materialization record, wheel receipts and manifest. Native install,
offline first chat and real-provider acceptance remain separate results. Earlier
omission exceptions retain their original scope; they are not upgraded to passes.

For Mac, the signed producer supplies its own final `candidate.json` and locked
materialized inputs. The handoff qualifies that signed payload and retains its
probe, manifest and inputs. Its complete package versions and source pins must
match the unsigned candidate; rebuilt Git/source wheels need not have identical
bytes across the two producers. Within each producer the wheel hashes remain
exact, and publication rechecks the final signed manifest against its own probe.

A published update is not proof that an existing Mac has adopted it. Installed
acceptance still uses the retained bootstrap and ordinary safe update owner, then
checks the original data identity, health, served assets and a real chat operation.


### Original complete Windows delivery

The same original-producer handoff accepts `windows-x86_64` from
`consumer-host-candidates.yml`. Its sealed ZIP and manifest remain bound to the
original application wheel, qualified host graph and frozen worker inputs. The
Windows row has `host` and no Mac `signedHost`. It also supplies the producer's
complete Setup executable, stable Setup copy, canonical plan, build receipt and
checksums. The publisher verifies the exact native command, compiler inputs from
the selected producer Git revision, and original clean Defender scan; these
private verification inputs are retained but are not public assets. This does
not claim Authenticode or SmartScreen trust for an unsigned Setup.

When this complete Windows delivery is selected, the release workflow skips the
legacy wheel-based Setup producer and its download. The original complete Setup
cannot be replaced by an online installer with the same name. Shared host/runtime
qualification still compares the packaged producer's actual component graph, and
the final publisher verifies all original bytes before creating the release.
The package smoke reports Windows checksums as additional inventory, not as a
second native installation test.

### Publish platforms independently

The platform-aware updater selects the newest ready delivery for the installation's
own target. The independent upload mechanism does not define release scope: an
application release covers every declared target at the same app version and source,
as specified by the [channel policy](../design/release-channels.md#publish-once-promote-the-selection).
Packages can build and upload in parallel; the channel selections advance together
after qualification. Each platform keeps its existing qualification requirements;
publication order does not change installation, idle admission, rollback or data
ownership.

First publish a complete ordinary release containing the platform-aware reader.
The publisher emits `platform-bridge.json`, bound to that release's version, exact
source and complete target set. Keep `independent_platforms` disabled for this
release. Older updaters continue to receive it through GitHub's latest-release
endpoint and can then discover independently delivered versions on a later check.
The publisher verifies this complete, reader-capable latest release before allowing
independent publication; a note saying that a bridge was released is insufficient.
A complete release of the newest version takes GitHub's latest marker from the
earlier bridge. The publisher refuses that, before it creates the tag, unless the
release source records the decision for older updaters in
`tool.amplifier.release.latest_promotion`: see the
[update floor](../UPDATES.md#update-floor-01375).

After that bridge is public, a later source may enable
`tool.amplifier.release.independent_platforms = true`. Its `native_targets` declare
the supported delivery targets. This separates uploads; it does not make targets
optional for an application release. Later releases may add targets beyond the
bridge's original set. The bridge keeps its own nonempty supported target set, immutable source and
original assets; new targets use their independently qualified delivery records
and advertisements without rewriting that bridge or requiring a new complete one.
Publish the original application wheel and source archive once,
with their immutable checksums and `application-delivery.json`. Independent
releases remain `latest=false`, preserving the complete bridge for old updaters.
Ordinary package installations use the qualified application delivery. Complete
packaged installations additionally require their own platform readiness record.

Supply an original qualified native producer as it becomes ready. For a platform
that finishes after application publication, dispatch the existing `release.yml`
with `platform_only: true`, the exact published `release_revision`, and
`consumer_selection` identifying the original application and platform producer
runs. This path reuses those artifacts and verifies them against the existing
public application; it does not rebuild or replace the application. Mac signing
and notarization remain with the Mac producer. Windows keeps its native Setup and
Defender evidence. Linux uses its qualified archive and manifest.

The publisher checks every existing asset before appending missing platform files.
It refuses conflicting bytes, preserves the global `SHA256SUMS` and other platforms,
and publishes `amplifier-unified-<version>-<target>.delivery.json` last. That record
binds the target, version, source, original application wheel, archive, manifest and
producer evidence. A partial upload without the readiness record is not offered
as an update. An uncertain publication is inspected before retrying; an identical
completed upload can be reused without overwriting it. The older online Windows
preview installer must not occupy the complete installer's asset name.

For historical sources, after verifying the published application or platform,
the same publisher appends
its unique availability advertisement to the complete bridge release. The
bridge's original assets and checksums remain unchanged. Advertisements identify immutable
version-release records; they do not supply installation authority or replace the
original package checks. A target uploaded without its advertisement is not yet
discoverable. Retry inspects and reuses identical bytes without replacing them.
Composition-capable sources use the explicit all-target transition above instead
of advertising as part of each upload.

An advertisement is a discovery entry, not a record. A reader selects only the
highest advertised version for its own target, so the publisher removes
superseded advertisements after it confirms the new one. An automatic check can
reuse a saved listing for its whole check interval, 24 hours at most, and then
downloads the entry that the listing names. A missing entry would fail every
automatic check until that listing expires. So a replaced entry stays for 48
hours after the first upload of a newer version of its target: the longest
interval and an equal margin. The publisher measures this with the upload times
that GitHub lists, and a target with an entry that has no usable time keeps
everything. A change that allows a longer check interval must lengthen this
retention too. The publisher always keeps the newest version of each target,
even when it is old; older entries stay only for the time protection above.
It never removes an original
bridge asset or a file of a version release: the delivery records there stay
the immutable evidence. A removal that fails leaves a harmless extra entry; the
publisher reports it, and the next publication tries again.

Discovery pages only these bridge assets, within a fixed metadata budget, and
checks the advertised asset inventory as well as each readiness record. It does
not restrict later targets to the bridge's original coverage or depend on the
ordering of GitHub's historical release list. A missing target
remains pending. A ready different platform
does not make this installation eligible, and an older candidate cannot downgrade
the installed version. If discovery cannot establish a result within its bounded
window, it reports an incomplete check rather than claiming the installation is
current. Publication checks catalogue capacity before adding an advertisement.
Removing superseded advertisements keeps the catalogue far below that budget.
If it fills anyway, publication stops before any effect; renew the complete
bridge then. Source acceptance,
platform publication and actual installed adoption remain separate evidence.
