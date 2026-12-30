# Release channels and online installation

Status: accepted direction, December 1, 2026; implementation and native acceptance
are tracked separately. This note refines the [update policy](../UPDATES.md) and
[consumer installation design](consumer-installation.md).

## One choice for the installation

| Channel | Selected packages |
| --- | --- |
| Recommended | Selected for ordinary use by the release owner after applicable qualification |
| Preview | Exact public packages whose declared post-publication checks passed |
| Experimental | New releases after required publication checks; later checks may be pending |

Recommended is the default. Setup offers an optional choice; Settings → Updates & repair
can change it later. Repair retains the choice. The setting belongs to the host
installation, including when a browser connects remotely. A version may be current
in several channels. Switching to an older selection waits for that channel to
catch up; it does not downgrade software against newer personal data.

## Publish once, promote the selection

A small public `channels.json` maps each channel and OS/architecture to an immutable
release recipe. That recipe selects exact application, runtime and verification
inputs by HTTPS URL, size and digest. Publish and check public downloads before
moving a pointer. Promotion changes one listing and reuses the same packages.
Every application release selects the same app version and source for all declared
platforms. Build and check their packages in parallel, then promote those selections
together. A pending platform keeps that application delivery open. Runtime versions
may differ: reuse each platform's compatible, qualified runtime without rebuilding
it for an unchanged dependency set. A failed lookup is explicit; neither GitHub's
Latest marker nor another channel is a fallback. End users need no GitHub account,
CLI, API access or package-registry connection.

For the [hosted application release](../RELEASING.md), automatic delivery
publishes immutable compositions first, checks their exact public recipes on
native runners, confirms the original installed-package smoke, and advances
**Experimental** across all declared platforms in one catalog commit. It retains
the original catalog parent and refuses a competing write. **Preview** and **Recommended** advance through staged promotion
(`.github/workflows/promote-release-channels.yml` /
`scripts/release_delivery.py promote-staged` or
`scripts/promote_release_channel.py`) once their qualification or soak gates
pass, or via an explicit `channels` override on `workflow_dispatch` when a
maintainer or release owner intentionally promotes multiple channels together
(legacy old-reader advertisement runs whenever **Recommended** is promoted).
Runtime compatibility and installed native replacement evidence remain required
where their inputs change.

The recipe binds the declared supported runtime as well as the application. A new
runtime can retain the same application. Custom sources and authored pins keep
their exact declarations and existing configuration owner. The
[managed-device update boundary](../UPDATES.md#independent-application-and-component-updates)
requires a verified prebuilt closure for packaged component changes; an uncovered
configuration retains its qualified environment without online package resolution.
A newer app, runtime or installer is never selected
independently in the middle of an operation. Withdrawal stops new selections;
installed users still need a corrective release or compatible repair.

### Native app in the same selection

**Integrated experience, private qualification in progress.** Extend this recipe,
not the catalog or the number of update owners. A v2 recipe can also bind the
native app's source, version, installed inventory and final installer asset.
The first supported binding is the complete Windows installer. Platform-specific
replacement still belongs to the existing installer; a recipe never supplies
commands or executable paths. Mac keeps its signing/Sparkle replacement owner;
Ubuntu keeps its system package owner. Their adapters need separate qualification.

The recipe's sequence orders the entire delivery. The host comparison separately
uses its application/runtime/manifest identities: a later sequence that changes
only the native app must not prepare a host generation or stop the service.
Native comparison uses the observed installation-owned app record, not the host's
version or a remote viewer's claim. A missing native record is not proof of a
headless installation, and an offer alone never installs or removes a desktop.
Headless installations continue to fetch only their host artifacts.

Produce and qualify the final installer first, then bind its immutable digest in
the recipe. The installer embeds the independently verified host and native
inputs, not a recipe containing its own hash. New recipes include their sequence
in the asset name, allowing a native-only change without a new host version or
replacement of an existing public asset. Packaging and source checks do not
establish signing, installed acceptance or channel readiness.

Brian accepted a one-time reinstall for this transition. Qualified complete
media carries the new reader before the single catalog cutover. Keep strict v1
decoding in that same reader for actual retained installation/recovery receipts
and the current catalog during private qualification; no parallel catalog or
permanent legacy channel is introduced. Old immutable assets stay unchanged.
The release owner must account for the actual older installations before
promotion; old readers are not promised an automatic v2 migration.

The Windows desktop phase reuses the UpdateManager intent and the setup owner's
request, lock and result. Ordinary Update covers the installation; desktop-only
replacement remains an internal setup operation, not a separate consumer choice.
Download and verify before app exit; preserve presentation through its existing
owner. An app-only maintenance exit must not invoke ordinary Quit/Stop. Replace
only native files and their completion record, then reopen the app and confirm
its installed identity. Keep the host process, delivery receipt, saved channel,
work and held input unchanged. Interrupted setup uses its existing saved finish
operation; an unconfirmed result is never a new submission.

An initial complete-media installation has its original qualified archive and
manifest receipt, not a public composed recipe. Explicit native-only maintenance
can use another complete installer's original producer receipt when its host
version, source, target, archive and manifest are exactly the current installed
selection. The same owner verifies the retained EXE and extracted native inventory
before app exit; it neither rewrites the host receipt nor invents a recipe or
sequence. This unsequenced path cannot replace a different native app after an
ordered `releaseSelection` has been accepted. Composed delivery keeps its existing
host comparison and release-order checks.

The installed native client requests this through the ordinary local command:
`update --json` submits `updates.install` for the service, components and installed
desktop. The exact checked recipe and channel stay with its original request
while the service restarts and its launcher settles. Independent component work
does not block desktop preparation. Setup's private `nativeOnly` discriminator
continues to limit that replacement to the desktop files.
The native caller retains its existing command identity before submitting it
once with `--request-id`; a lost command reply is observed by that identity,
never automatically submitted again. Confirmed pre-extraction refusals and
settled download cancellations permit a new explicit attempt. Completed update
results are retained as history; current installed parts are observed separately.
UpdateManager captures its checked selection and keeps one current
`nativeUpdate` result alongside the existing update state. The setup records,
not that projection, authorize extraction and replacement. `service status
--json` returns the current result without scanning files or replaying work;
an admitted Check reobserves the original setup operation. A known service-only
installation has no desktop part. Missing setup evidence is unverified, never
permission to add a desktop.

After verified staging and successful local view preparation, the app starts
its installed completion helper with only the operation and its own process
identity. A fixed private-pipe ready/commit exchange binds the retained stage
digest. The helper retains the exact process handle, waits for that app to exit,
then invokes the existing replacement and launch owners. Failure before commit
leaves the app open; the app cancels view preparation and restores input. No
elapsed time proves process exit, and no browser command supplies an executable
or filesystem path. App launch submission and actual restored-window acceptance
remain distinct evidence.

Windows staging uses the same final installer in its fixed `/NATIVESTAGE`
extraction mode. The installed owner verifies that EXE, creates the private
`temp/native-<operation>/source` folder, and holds its exact directory identity
without delete sharing until the original extractor exits and the native
inventory is verified. This mode extracts only native files: no host, Python,
WebView preparation, bootstrap, service or app-close action. The native file
entry is excluded from Inno's rollback log; Inno never retires the caller's
folder. The existing setup request family retains
`online-<operation>-native-stage.json` with the captured input, host witness,
source identity and extraction phase. Only a verified ready result permits the
caller to request app-only exit. Reobserving an incomplete result never runs the
extractor again; cancellation retains process ownership until that original
extractor ends. Ordinary Repair still requires external source files. Its only
inside-installation exception is this exact ready native operation, whose input
and source identity are checked again before replacement and continuation.

The initial v2 native promotion requires a final installer produced from this
extraction-mode source and its actual stage-only qualification. Earlier Inno
installers may ignore an unknown switch and enter full Repair; they must never
be selected for this path, even if their old artifact digest is valid. Reuse
their unchanged host/native payloads when composing the new final installer,
then bind that new immutable EXE and its producer evidence in the v2 release.

Windows keeps the five-field installed native inventory as the file authority.
Its existing completion record may also retain
`desktop.releaseSelection = {sequence, recipeSha256}`: the last accepted ordered
selection, hashed from canonical validated recipe JSON. This is an ordering floor,
not evidence of current installed bytes. Native-only admission rejects an older
sequence or changed recipe at the same sequence. Only an exact v2 native selection
matching the verified inventory advances it. Ordinary offline Repair preserves
the floor even when its embedded inputs have no final installer recipe, while
recording its actual installed inventory. No host delivery receipt or separate
operation ledger is rewritten to remember native ordering.

This ordering is the implementation plan, not an installed-update claim. Full
Repair currently replaces host files and is not a substitute for native-only
maintenance. Channel promotion currently refuses recipes with a native binding;
enable it alongside the installed replacement proof and its exact package binding.
Host package smoke alone must not advertise native replacement. Automatic,
stopped-service, combined host/native and remote-viewer
updates remain explicit follow-up slices. Remove each platform's independent
update controls as its common path becomes usable, not before its replacement
exists. No new scheduler, updater service or parts database is needed.

## Reuse packages without another runtime loader

The common application package contains the server, paired built web client and
application content. A platform runtime contains private Python, native libraries,
dependencies and captured sources. Reuse requires the same compatibility inputs,
including host and worker dependencies. Native signed files remain unchanged.

The producer takes a credential-free declaration of supported profiles, provider
sources and enabled behaviors, collects their complete dependency closure and
freezes its source and package identities. Already included provider wheels do
not authorize guessed source aliases: the producer must bind the authored
declaration to the same selected revision and package. Secrets and user settings
are not producer inputs. Private sources require a separately authorized delivery
boundary and cannot enter public assets by virtue of being installed on a test
machine. The public catalog still selects one recipe per target, not a private
per-person variant.

The existing native producer reads committed declarations from its exact selected
source: `components/consumer-runtime.configuration.json` for Mac and Linux, and
`components/consumer-runtime.windows.configuration.json` for both Windows
architectures. Windows retains the same profiles and providers; its public
behavior closure excludes Android and terminal inspectors (POSIX-only imports)
and iOS testing (requires macOS/Xcode). Their repositories and modules are absent
from Windows runtime coverage, not imports skipped during qualification. The
complete target matrix freezes each required configuration group once; a single
target freezes only its own group.

The same collector accepts an explicit `--configuration` file for an owned build.
Both declarations use the bounded `{schema_version, profiles, providers, behaviors}`
shape; provider rows contain only `module` and `source`. Each source-freeze receipt
binds its normalized digest and that group's native builders reuse the exact
retained declaration, lock and source choices. Changing or dropping the declaration
after freezing refuses the build. No personal settings or credentials are copied,
filtered or changed, and an uncovered configuration never gains an online fallback.
The publisher selects `consumer-frozen-sources-windows` for new Windows builds and
`consumer-frozen-sources` for Mac/Linux. An immutable historical Windows original
must explicitly name `frozenArtifact: consumer-frozen-sources` in its host selection;
there is no fallback when the selected artifact is missing. Both original receipts
and captured declarations must agree on their configuration digest.

Including a provider or behavior in this build declaration does not enable it in
an installation or change any saved choices. It establishes which exact sources
the producer must collect and qualify. The current declaration covers public
sources only. A custom extension's executable modules still need an authorized
runtime package. Its declared bundle content can use Foundation's ordinary
asynchronous source loading and transitive includes, including after Reset has
removed the regenerable source store. The session-local content resolver acquires
those sources through the existing store, then captures them before worker
preparation; it never installs dependencies or replaces packaged executable
sources. Continuations retain that captured content. Ordinary user/workspace
skill discovery stays with the skill loader, outside bundle-content capture.
Fresh provider and metadata probes use the current channel package even when an
older component generation remains saved. Explicitly qualified component
generations and suspended workers keep their own interpreter binding.
Source declarations and portable tests alone do not qualify executable packages.

Compose both into the existing complete payload layout, verify its full selected
inventory, then use the ordinary preparation, activation and recovery owners.
There is no overlay loader, live package resolution or second update service.
On POSIX the selected qualified application generation is its final serving
location. Routine updates do not copy it back, restart a second time, or retain
a predecessor for deliberate downgrade. Existing retention removes unused owned
copies after real process and continuation references end. Windows keeps its
separately qualified interrupted file-switch recovery; that transaction repair
is distinct from an earlier-version restore feature.

## Familiar installation, shared behavior

Windows uses Inno Setup for generic setup presentation and bootstrap files. Mac
uses Apple's signed, notarized `.pkg`. Ubuntu and Ubuntu in WSL use a small `.deb`;
bash remains a supported entry. Each enters the same installation/repair logic.
Native package managers own bootstrap files; Amplifier owns downloaded runtime
and application files. The two never update the same files.

An installer can download current packages without being rebuilt. Rebuild it when
its own behavior or bootstrap requirements change. Setup must remain useful when
the installed application is broken. Discovery, safe pause, personal-data
preservation, service registration and authenticated readiness retain their
existing owners. Package scripts do not guess a person's account or run their
host as administrator.

The selected installation backend owns phase deadlines and recovery. The neutral
bootstrap waits for that owner's result; it adds no overall deadline that can
terminate the owner while a maintenance or finish child is still running.
Windows Repair can retire an unused preparation beside a currently verified,
stopped installation without starting it. Existing task/process and exact-stage
checks still apply; an unfinished replacement remains unknown. The new operation
preserves the stopped preference and keeps the earlier failure as history.

## Certificate trust

Mac setup uses machine-wide trust for the exact installation's local HTTPS CA,
using the normal Installer authorization. This changes trust scope, not sign-in
permission. Chats, credentials and private keys remain under the intended account.
Readiness must recognize system trust as well as retained valid user trust.
Preserve existing valid identities across updates and repair. Cleanup identifies
the exact owned certificate; it never removes certificates by display name.

Publisher signatures and browser TLS trust are separate. Ubuntu trust does not
establish trust in Windows Edge accessing a WSL host. Setup handles the browser's
actual trust location and reports unfinished authorization plainly.

## Qualification and transition

Check channel selection, promotion, withdrawal, concurrent pointer changes and
channel switching using exact public selections. Qualify fresh install, existing
install conversion, same-release repair and interrupted repair with preserved
chats/settings/Stop. Exercise actual native trust and service behavior; mock
passes do not establish it. Reuse unchanged tests and upload immutable packages as
they become ready through the [release guide](../validation/release-qualification.md).
Package upload, all-platform application delivery and actual installation remain
distinct outcomes. An explicit installer-only or runtime-only correction need not
change the shared application version.

Keep published old assets usable by installed readers during transition. Remove
superseded source paths when their consumers move; do not leave parallel setup
resolvers, private registries or competing lifecycle owners.

The transition release retains the complete payload understood by older
launchers. Publishing new assets does not itself advertise that transition.
Before advertising it, all declared targets need verified public Recommended
recipes and the complete-payload bridge. The running app admits a composed
update from either its bound stable bootstrap or an exact selected generation.
Activation proves that the actual installed bootstrap can read the candidate;
publication alone does not. A compatible immutable generation remains the final
application location, so subsequent application updates need no routine stable
copy or second restart. A real incompatible or security-sensitive bootstrap
change uses the existing installer/launcher owner, separately from ordinary app
selection. Existing unfinished transition records keep their exact recovery
meaning.

A complete archive assembled by the canonical composition owner can supply this
bridge without a new native runtime build. Its distinct evidence binds the
retained qualified runtime, common application, full manifest inventory, sealed
archive, public bytes, native package smoke and Recommended selection. Keep that
provenance instead of fabricating an original native producer receipt. Legacy
manifest acceptance and current package smoke do not themselves claim actual
old-host adoption; that remains an assigned installed trial.
