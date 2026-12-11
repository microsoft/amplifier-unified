# Installing Amplifier and retaining an existing installation

## One guided lifecycle

**Accepted consumer direction, December 3; platform qualification is incremental.**
Native and shell/headless are two entrances to the same installation lifecycle.
Recognize the current installation, offer Install/Update/Repair, prepare without
interruption, then use the [shared update choices](../UPDATES.md#one-consumer-maintenance-experience)
only when affected work cannot continue. Product-controlled defaults advance the
chosen safe task. Do not add a vague Yes/No Stop question or treat user cancellation
before effects as a software failure. Repeated Return must not approve a newly
appearing permission or destructive decision.

Fresh native setup guides local computer/browser access and real OS consent in
the same journey, then continues into Amplifier. Existing installations retain
roots, identity, preferences and selected channel, and return to their work.
A deliberately stopped installation stays stopped until Start/Open is chosen.
Shell/headless uses the same operations without installing a display or silently
exposing remote control. Required permission that cannot be obtained unattended
is a concrete unfinished step, never fabricated readiness.

Repair preserves personal data and restores working software through its existing
owners, including when the app cannot open. Reset is a separate explicit clean
start for named settings, connections and local credentials/access grants; it
keeps software and chats by default. Uninstall removes this installation's app
and owned services and keeps data by default. Deleting owned Amplifier data is
an unchecked separate choice, never arbitrary workspace or remote-host removal.
OS-managed permissions and provider account keys retain their own revocation
owners. These tasks share assessment and operation identity, not destructive
fallbacks or a second recovery store. The mechanics and current limits below
remain evidence for individual paths, not a claim of complete parity.

Managed computers cannot reach PyPI or pythonhosted.org. Native and shell/headless
consumer installers, Repair and updates therefore use complete release payloads:
Python, application and worker dependencies, and included Reach/Sandbox software
are prepared before delivery. Installed consumer operations do not fall back to a
package registry or build missing dependencies. Disposable offline journeys prove
this separately from network access to published releases and AI providers.
Developer source installs are not a substitute for this consumer path.

Included Sandbox engines use the same immutable platform runtime as Python,
for native and headless installations. The producer checks each engine's loader
dependencies independently of Python: macOS permits system libraries and the
captured engine closure; Linux records its required glibc versions and permits
the system C ABI plus captured libraries. Only QEMU's system executable receives
the upstream macOS Hypervisor entitlement. These package checks do not establish
guest readiness, hardware acceleration or supported minimum OS versions; those
remain actual platform qualification outcomes.

The existing environment resource ledger retains the exact included engine
prefix before a guest starts. An unfinished setup keeps that same dependency in
its existing private setup record; confirmed completion releases it. Public
Sandbox inspection supplies the actual dependency; an uncertain result keeps
the original reference. Stopping a guest
keeps its engine, and confirmed removal releases it. Application housekeeping
reads that ledger without initializing Sandbox and protects referenced runtimes
through its existing snapshot checks. App updates do not switch an existing
guest's engine or add another retention store.

Complete native and shell installations carry the selected frozen Reach archive
in their qualified runtime. The application/runtime contract binds that selection;
the existing bootstrap extracts the local archive into its ordinary cache. Missing
or damaged packaged input requires Repair, never a registry or first-use network
fallback. The one-time transition needs the updated installer; immutable earlier
packages retain their original meaning. Helper activation, OS consent and pairing
remain Reach-owned.

The offline Linux installer uses the verified full package for final browser
guidance and desktop entry, just as online setup does. Its bare bootstrap copies
only the archive verifier. A completion failure retains the confirmed installation
and operation identity; it does not replay setup or lose that result.

Ubuntu's combined native package can also include an exact complete host ZIP.
The existing Ubuntu producer takes `--host-archive`, `--host-archive-sha256` and
`--host-manifest-sha256` together, verifies the complete inventory and its locked
Python, and embeds the unchanged ZIP beside the bootstrap. Its fixed
`amplifier-setup` launcher supplies that selection to the same setup reader, so
native Install and Repair need no catalog, release download or package registry.
The bootstrap still verifies the archive before running its backend; missing,
damaged or wrong-platform media refuses without an online fallback. This mode
keeps the existing channel preference (Recommended for a new installation),
does not select a published recipe or claim publication, and does not switch
channels during setup. Normal Settings can change the channel later. Discovery,
confirmation, privacy consent, preparation, activation, stopped-state retention
and native completion remain the same existing owners. dpkg installs only the
shared native app and setup media, never a person's host, trust or data.

Linux desktop updates use the same captured `nativeUpdate` request as Windows.
Only successful native Setup associates a completed per-user installation with
the root-owned desktop inventory; merely finding the shared app never adds it
to a headless installation. The selected complete Ubuntu package is an immutable
official release asset. The existing updater settles the selected service first,
then prepares that package without stopping the service. The native app saves
its windows and agrees to exit through `update --finish-native`; the installed
POSIX setup owner waits for that exact process, asks the ordinary OS package
manager for approval, verifies the installed inventory and reopens the app.
The service, chats and data remain running and unchanged. Preparation, uncertain
package-manager results and completion are observed through the same original
operation; a status read never repeats installation or an approval prompt.
The existing install lock stays held by the waiting package command if its
finisher exits. An explicit Check can then verify the current configured package,
native files and host after that lock is released. A healthy current installation
ends the old attempt's blocking role without rewriting its unknown outcome or
requiring a dismissal, another install, or a scan of unrelated processes.

### Product name and installed command

New installations present **Amplifier**, and the public terminal entry is
`amplifier`. Reinstall uses the existing installation owner to replace its old
entries while retaining data, settings, work and channel choice. An existing
unrelated `amplifier` command is never overwritten with a forced tool install.
The shell installer invokes the entry in its own package environment, including
when an explicitly selected older release still calls that entry
`amplifier-unified`; it does not use another product found on `PATH`.
Likewise, an installed update uses the verified absolute entry owned by its
installation. A different command earlier on `PATH` cannot redirect that update
or block an otherwise usable installation.

Existing service registrations, package records and certificates keep their
identity until the operation that owns them replaces them. Historical technical
identifiers and exact legacy readers are not additional consumer commands.

### Current in-app Repair and preference Reset boundary

The browser reads a host-bound Repair assessment from `maintenance.repairInfo`.
It names the connected installation, offers the installer guide, and can reveal
the verified installed terminal command for a headless host. Reading the page
does not prepare software, invoke a prior launcher or start Repair. An unfinished
operation is reported without a new command. Native entry and the external
installer retain the actual identity, consent and replacement owners; browser
OS detection never selects another machine's repair path.

The first consumer Reset scope is **preferences**, on POSIX hosts only. It names
Global appearance, suggested messages and notification presentation, and does
not claim a complete clean start. Preview binds the originating client and exact
owner preimages. Confirmation applies only those three owners under the existing
reset journal, with a targeted recovery archive and an operation-bound durable
outcome. Notification delivery credentials are neither reset nor copied into
that archive. A partial or unknown effect cannot be replayed. Browser-local
profiles, other appearance records, connections, access grants, installation and
TLS identity, update choices, chats, drafts and queues remain outside this scope.
The older broad recovery command remains a separate explicitly selected path.

### Clean-start Reset

**Start fresh** is a separate choice in the same Reset page. It keeps installed
software, chats, workspace files, drafts and held input. Before confirmation, the
host names the exact preferences, saved AI connections, locally held credentials
and access grants that its existing owners can clear. External provider keys,
OS permissions, native client credentials and grants held on another host are
named separately; clearing a local copy does not claim remote revocation.

The request uses `maintenance.reset` with the exclusive `parts: ["cleanStart"]`
scope. Preview is read-only. If the selected shared settings home also serves
other Amplifier apps, the person must explicitly include that named shared scope
and request its updated preview. The confirmation binds the exact originating
client, operation, choice and owner preimages. Active or unknown work and
unsupported retirement refuse before credential changes; warm idle workers use
the existing exact-owner retirement operation. Reset never cancels a conversation
to make itself admissible. A changed owner or an uncertain issued effect is not
permission to try the operation again.

The shared-settings participant clears the named global voice preferences and
`bundle.active` through the existing settings writer, so a refresh or restart
cannot restore the cleared choices. It keeps workspace overrides, bundle source
and release-default policies, and unknown nested settings; effective defaults
continue to follow their ordinary owners. The existing SQLite outcome commit
captures that refreshed projection, including preserved scoped defaults, before
reporting success.

The existing reset journal keeps secret-free progress and the hash of a narrow
result token. It does not keep cleared credentials in a recovery archive. Reset
signs out browser sessions; the original browser may use that token to read only
its fixed operation result, including from the normal sign-in page. This does
not grant sign-in, a new client, state access or another action. An unavailable
or unknown result remains unknown. The caller never repeats Apply on reconnect.
When the same journal proves that no settings or access participant began, the
original client may clear its pending browser receipt and explicitly review a
new Reset after current work settles. That does not rewrite the original failure
or imply that idle-runtime retirement completed. Once any participant might have
acted, the result stays unknown. The existing preference-only Reset remains
distinct and retains its original
scope and recovery rules.

A native Reset entry opens the same selected local installation's signed-in Reset
page. It grants no extra authority to a restricted native viewing connection.
The native app's ordinary credential and OS-consent owners remain responsible
for their separately named scopes. A Settings link only navigates; it does not
preview, confirm or start Reset.

Windows clean-start Reset enters the same direct-client,
shared-home-consent and private-snapshot admission as POSIX. Native participant
and retention qualification is retained separately from the combined app-service
proof and ordinary installed-user acceptance; source enablement is not delivery.
Preference-only Reset and the CLI/emergency Reset remain unavailable on Windows.
The clean-start adapter uses the same reset ledger, success order and
participant locks; it does not add a Windows recovery store. Private archives and
ledger replacements stream through the existing checked private-file publisher.
The retention lease uses the existing Windows byte-range lock. Cleanup validates
the complete retained successor before retiring an older set, checks passive
process references, and removes only identity-bound members through the native
directory owner. The ownership marker remains until all other contents are gone.

The recovery promise distinguishes an interrupted process from universal
power-loss durability. Intent precedes participant effects; checked file and
directory flushes precede a committed success order, and pruning follows that
order. A native flush or post-publication validation error propagates even when
the new name or deletion is already visible. Missing or ambiguous evidence never
authorizes replay or deletion. Windows uses `FlushFileBuffers` on checked private
local-NTFS handles with write access, without enabling volume privileges or
falling back to an unchecked API. Native flush observations do not establish
POSIX directory-fsync equivalence, storage-device guarantees or a tested power
cut. The focused native cases must exercise the actual overlapping directory
pins and archive/ledger lifecycle; passing a separate API discriminator or a
portable model does not qualify combined or ordinary installed consumer Reset.

### Per-user removal and retained-data reinstall

The common POSIX removal owner removes the selected consumer host's program
files and its owned per-user service. It keeps data by default. Its read-only
`remove-plan` binds the account, original installation and roots, application
selection, service and exact paths. Confirmation must match that plan. Normal
stop, native session leases and process checks precede deletion; changed work,
registration or filesystem identity refuses further effects. Deletion uses pinned
parent descriptors and does not follow links or cross mounted filesystems.

For the separately selected local database deletion, the existing read-only
SQLite owner stays open through normal stop and the final committed-state
snapshot, without holding a stale read transaction. The channel-settings reader
closes its own connection. Before any selected file deletion, all original
identities are checked again after shutdown; replaced WAL or SHM files are
refused even when their bytes match. These checks preserve the consented objects
rather than treating SQLite sidecars as interchangeable.

Removal uses the existing `consumer-setup-operation.json` journal and ordinary
prior-operation archive. It records intent before effects and preserves an
uncertain outcome. The external verified bootstrap retains its staged runtime
through the plan and confirmation, so deletion does not depend on the installed
launcher continuing to exist. `observe` reads the original operation; when its
reply was lost before the caller received a handle, `remove-observe` requires the
original root and exact offered plan. Neither route repeats removal or starts a
host. Cancellation before confirmation has no removal effects.

The separate, unchecked data choice is deliberately limited: it names present
local `app.sqlite3`, its WAL/SHM files, and `sessions` entries, excluding any saved
workspace. The database contains other local app state as well as the chat
index. This choice is not complete data deletion. Shared history and connection
files, TLS material, ownership roots and workspace files stay; a workspace stays
even when Setup originally created its directory. Broader credential, grant,
history and certificate removal belongs to those existing owners, not a tree
walk of the shared home.

A completed removal retains the private installation record, roots, application
pointer witness and update channel. Ordinary Setup recognizes that exact completed
operation with absent software and service, then creates a distinct reinstall
operation and archives the removal receipt. It qualifies the replacement through
the existing payload owner and keeps the retained roots and settings. A stopped
installation remains stopped unless Start/Open is explicitly chosen. Unknown or
changed removal evidence does not authorize reinstall or replay. Native callers
may retire only their stale removal marker after observing the distinct completed
installation at the same root; unrelated access-setup uncertainty remains.
The verified online backend also accepts the exact saved installation operation
for passive observation or an explicit Start. It delegates both to the existing
Setup operation owner; reopening never repeats a previously admitted Start.

Linux uses the canonical systemd owner. WSL additionally removes only the exact
account/distribution-bound sign-in keepalive registration, without terminating the
distribution. Darwin uses the per-user launchd owner and Mac-specific local
filesystem and ACL checks. The result explicitly reports `scope: per-user-host`
and `nativeApplicationRemoved: false`: it does not remove a Mac app in
`/Applications`, its privileged helper, a system-installed Ubuntu package or an
OS trust entry. Windows retains its separate native removal owner. An unconverted
script installation without a consumer binding is not admitted by this route.
Source and temporary-fixture tests do not establish installed platform acceptance;
actual removal/reinstall acceptance remains pending.

### Shared native software removal

Full native app removal is a separate explicit administrator choice. Its confirmation names that the shared Amplifier application and Installer will become unavailable to every account on this computer. That choice does not authorize removing another account’s data, credentials, drafts, services or running work. Current-user host removal and optional current-user native-settings cleanup remain separate named choices, with keep-data defaults.

The existing native/Installer owners must refuse active app, helper or installation operations and changed identities before removing the exact signed, fixed software bundles. They never terminate another account’s work or treat one signed-in user as proof of exclusive use. Ordinary OS approval supplies permission for the named shared-software scope; a signed-out account’s possible future use is not an exclusive-use requirement. Shared or unproved certificate trust remains explicitly retained, and retained TLS identity is not a prerequisite for deleting app software. Partial or unknown results keep their original evidence and cannot be represented as complete removal.

This shared-software direction does not change the current per-user result above. Full native removal and its installed acceptance are a separate pending implementation.

### Installed payload and platform acceptance

Setup installs a complete, selected application payload. The runtime, host,
included conversation modules and required dependencies arrive together; a
consumer must not need a package registry connection to assemble them. Provider
traffic remains necessary for an actual model response. Custom dependencies keep
their own preparation policy and are not silently replaced by the included Work
configuration.

Fresh installation and migration are separate acceptance cases. A current
installation successfully updating itself does not establish either case. Native
Windows, macOS, Linux and WSL need their own evidence. WSL uses the matching Linux
payload inside the selected distribution; it never adopts a Windows-native task
or moves history between operating systems.

## Stop during candidate preparation

Consumer candidate preparation now asks its current file owner to stop between archive
members and bounded 1 MiB reads/writes. The existing settled-thread owner still joins
all started reads, writes and owned-stage cleanup before cancellation returns; parallel
validation retains its two-reader limit and ordered errors. Successful preparation still
verifies every required byte before qualification. Cancelled preparation publishes no
validated receipt or active pointer, and no thread or cleanup is detached. An in-flight
OS operation or synchronous cleanup can still delay shutdown; this is not a hard Stop
deadline. Focused real-archive cases cover repeated cancellation, both readers,
composition cleanup and final inventory. A local 1,026-file/17.8 MB complete-inventory
comparison measured 75.0 ms baseline and 81.8 ms with checks; native Windows timing
remains separate.

## Find the existing owner before changing anything

`consumer_setup_discovery` reads only the current account's canonical generated
LaunchAgent or systemd service. It validates its command, environment, writable
roots, launcher/bootstrap and current application selection. Discovery returns an
opaque witness, not editable source-folder instructions. Preparation repeats that
discovery and rejects a changed witness. Windows uses its native Task Scheduler,
private-file and process-identity owners in `windows_consumer_adoption`.

The outcomes are fresh, script, consumer or blocked. A completed consumer
installation uses its existing updater for routine updates. An explicit external
repair may instead select the same or a newer supplied package, independently of
that updater. Discovery validates the private installation binding, saved identity
and canonical launcher without trusting damaged old package bytes. Ambiguous/custom registrations, foreign
roots, changed launchers and unavailable service managers remain visible refusals.
Neither a plausible folder name nor an executable found on Setup's PATH proves
ownership. Discovery alone never claims a healthy server or starts one.

A historical consumer setup result may remain unknown after its current host is
healthy. Authenticated current discovery and the existing idle/maintenance guards
can then authorize a separately confirmed Repair. Preparation rechecks this proof
under its normal lock and retains the untouched unknown record in the existing
previous-operation file; it neither replays nor declares the old action successful.

New POSIX packages write the private `bin/amplifier` launcher. Existing records
may retain their exact `bin/amplifier-unified` launcher; normal updates, repair
and unfinished setup preserve that name and the service registration. A completed
keep-data removal followed by reinstall writes `bin/amplifier` without renaming
data folders or creating an alias. A file already at that new launcher path is
a collision, not permission to replace it. The service identities stay unchanged.
New online and offline Linux installs default to `~/.local/share/amplifier`.
Setup also checks the former `amplifier-unified` and `amplifier-host` default
folders, including saved recovery/removal state. A single existing folder still
needs ordinary ownership discovery; multiple present defaults require an explicit
destination. Setup never treats a foreign folder as permission to create a second
installation beside it.

The old generated Python entry point and its software prefix are read only as
installation identity data. Setup never executes that entry point or its Python;
preparation uses the selected sealed payload, and stopping the old service uses
its exact generated registration and the service manager. A recognized uv entry
point or owned software directory may therefore retain `0775` permissions. The
dedicated entry-point reader still requires a bounded, stable, account-owned
ordinary file with one link, no special mode bits, and the recognized Python AST
and same-directory interpreter. The selection binds its bytes, file identity and
ordinary owned prefix/bin directory identities, so a changed selection is refused.
The canonical bootstrap package digest also binds the saved application pointer;
uv's shared metadata-file links remain identity inputs, never executable authority.
Its metadata inputs use the same bounded, stable, no-follow owned-file reads,
without changing the canonical digest or allowing shared links for the entry point.
Adoption uses the same owned software-prefix reader. No software permissions are
changed. Service records, application pointers, data, workspace and ownership
folders keep their strict readers; this exception does not apply to them.
Retirement and rollback compare or restore the saved pointer and registration;
rollback never starts the old program.

For a recognized Linux script installation, an account-owned `~/.amplifier`
folder writable by another account is a recoverable permission choice, not an
ownership failure. Discovery remains read-only and binds the folder's device,
inode, owner, group and mode to its opaque selection. Setup offers **Make this
Amplifier folder private and continue**, naming the folder and preserving its
contents and ownership. Noninteractive use requires both `--adopt-existing` and
`--make-shared-private`; the public prepare request carries `makeSharedPrivate:
true`. Ordinary adoption consent alone never authorizes a permission change.

The existing setup journal records that intent before one descriptor-bound
`0700` mode change. A no-follow traversal validates the unchanged account-owned
folder and its enclosing directories, then repeats the canonical service,
launcher and app selection immediately before and after the change. This narrow
recovery supports ordinary local Linux filesystems only and refuses additional
ACLs, foreign/ambiguous ownership, special permission bits and writable enclosing
paths (apart from root-owned sticky traversal). It never walks contents, changes
ownership, edits an ACL, stops a service or rewrites files. macOS and Windows keep
their existing rules. Unconfirmed effects remain unknown in the same operation;
observation never repeats the change or restores broader permissions. Normal
strict preparation and adoption follow only a confirmed permission change.

For a recognized script installation, software goes into a separate private
folder. The existing app, shared configuration, session-ownership and workspace
roots remain in place. Saved chats, native identities, credentials, TLS/sign-in
identity, origins, ports, component choices, held input and Stop revisions keep
their original owners. No database restore is used to roll back software.

A stopped conversation's saved configuration failure is not executing work.
Setup shares the updater's conversation-activity checks and binds retained
configuration holds into its existing snapshot. The stopped-service and native
lease boundary still exclude writers before replacement. Changed holds, active
work and pending or unknown workspace handoffs refuse the old preparation;
installation never clears a hold or retries its configuration operation.

A saved pause is also dormant after normal service shutdown and exit of the
worker processes. Cold Setup uses its existing service, generation-lease and
native-writer boundaries; it does not require an in-memory runtime to reinterpret
the paused turn or its delegates. Replacement preserves their continuation and
held configuration byte for byte. A running or unconfirmed service, live worker
lease or conflicting native writer still refuses replacement. Setup never
resumes the work itself.

A script service can be installed before its first worker creates the registered
session-ownership folder. POSIX Setup retains that absence instead of creating a
placeholder. Discovery binds the exact generated service path, missing suffix and
nearest ordinary account-owned, non-writable-by-others ancestor identity. Present
ownership folders keep their existing strict checks. Preparation additionally
requires no native or unknown session-store material in the canonical shared
projects or legacy app sessions. A failed first input's `unified` display record
and the host capture writer's `context-intelligence/{.unified-append.lock,events.jsonl,metadata.json}`
remain intact. The host can write those capture files before worker admission,
also for its own `unified-*` support session; capture metadata's initial `running`
status is not a worker or ownership receipt. Unknown capture entries still refuse.
The exceptional check reads names and
file metadata only, with a limit of 4096 entries; excess or uncertain evidence
refuses preparation. It never constructs a session store or reads transcript bodies.

The saved adoption snapshot binds this absence. Pause, activation and rollback
recheck it under the existing stopped-host/repair-lock and worker-lease rules.
An appearing folder, changed ancestor or native history refuses the old operation.
Only this proven unused case omits native lease acquisition, which would itself
create the folder; present roots still acquire every historical chat's normal
Foundation lease. A later ordinary worker creates the retained ownership path.
Its new state is preserved, never removed to satisfy an earlier rollback snapshot.

An existing POSIX script installation with local-only HTTP keeps that connection:
TLS is disabled, no public origins are published, and the configured loopback
binds must yield an admitted numeric local address through the normal health
owner. Setup returns `network: {mode: "retained-loopback-http", origin: "http://..."}`
without CA metadata and opens it without a certificate guide. It does not create
TLS files, change settings or install trust. This is not a fallback for broken
HTTPS or remote HTTP. Fresh installations still prepare HTTPS; existing HTTPS and
native Windows retain their certificate checks.

## Prepare, activate and recover

The shared native/Linux entry is `python -B -I -m
amplifier_web.consumer_setup --request FILE`. It accepts bounded JSON with
`schemaVersion: 1` and an explicit action:

* `discover` takes `destination` and returns an opaque `selection`.
* `prepare` takes that exact selection plus `archive`, `destination`, `delivery`,
  `revision`, `version`, `target` and optional `startup`/`port`. An existing
  installation retains its port. Missing destination parents are created privately
  only after discovery is revalidated.
* `activate`, `observe`, `start` and `rollback` take the saved
  `operation: {id, root}`. Returned results retain that correlation.

`consumer-setup-operation.json` records intent before effects. Preparation stages
and qualifies exact payload bytes, retained conversation runtime compatibility,
and bounded private rollback evidence. It starts no host. Activation rechecks
saved work/configuration and original service identity, acquires the existing
repair/native writer/pointer locks, and replaces only the software binding and
service registration. An uncertain manager result is observed, never repeated.

A failed script preparation may offer a new selection in the same folder when
the original receipts prove that no payload or data binding was created. An
explicit retry preserves those receipts in the existing repair folder and
rechecks the current installation; partial or uncertain effects still need their
original recovery.

Windows repair preserves verified existing shortcuts and Apps entries, updating
only their version through the shell owner. If payload replacement completed but
that final step failed, `consumer_online_windows --continue-finish --request`
can finish the exact saved request after verifying its completed payload, unchanged
entries and stopped service. It never repeats replacement or starts the app.

Native Windows program files use streamed private publication and verification
against the selected inventory's exact sizes and digests. Small private settings
and manifests retain their separate 1 MiB bound. If replacement completed but the
native app copy did not, explicit Repair can complete only an exact matching
subset of that saved native selection after the current payload, stopped task,
process and maintenance guards pass. Existing matching files stay in place;
unknown or changed entries refuse recovery. The same Repair then installs its
newly selected application through ordinary maintenance before reporting success,
so an older app's broken native reader is not left as the repaired result. The
installation stays stopped, and the original request and failure remain retained.
This does not expand the completed-record requirement of `--continue-finish`.

For an interrupted Windows online preparation, discovery may offer explicit
Repair without claiming the earlier outcome. The existing setup/refresh locks,
current qualified payload and exact task must pass. A running host must confirm
its private authenticated identity; a stopped installation must pass the normal
native stopped-process proof, with no live installed-runtime or data-folder
references. Both refuse unfinished maintenance and recheck current selection and
task state after their one process observation, just before removal. Only then
may the existing removal owner retire that exact private staging directory.
The original request and unverified operation remain in `temp`; partial cleanup
can continue only for the same directory identity. A new repair uses the current
installation and startup policy. Ancestry is checked before staging and again
before maintenance; a missing old journal alone authorizes nothing.
Child failures retain only closed command/error facts in a private file beside
the original phase request. A separate local-only file keeps the existing command
owner's bounded, redacted explanation; it is excluded from app state and exported
diagnostics. Both files retain the first failure and are diagnostic evidence, never
recovery authority. An unavailable diagnostic write does not mask the original failure.

The online bootstrap reports the actual failed phase and the existing
`update_diagnostics.exception_facts` fields. When its caller requests a result
file, one bounded stderr marker projects only the fixed phase, known error type,
OS error code and validated code location. Inno validates those fields before
keeping them in its ordinary Setup log, together with wrapper phase, started,
exit-code and output-capture facts. It never logs raw child output, result JSON,
messages, requests or local paths. A post-install failure keeps Setup's exit
nonzero even when Inno catches the callback exception. Failure to save the result
is reported separately from the installation outcome; it neither overwrites an
earlier result nor repeats installation. Temporary-file cleanup stays unchanged.

For a completed POSIX consumer installation, explicit preparation may replace a
finished prior Setup operation. The same operation record owns a private repair
folder containing the staged program, the original installation record and raw
application-selection bytes. The new package is independently verified and its
retained worker compatibility is qualified before the normal service pause.
An owned service reported as starting, including a launchd job repeatedly
failing to start, need not become healthy before Repair. Preparation retains
that service state; activation uses the same exact-registration stop and
confirms it stopped before replacement. An uncertain stop is never repeated.
Under the stopped host's repair and native conversation leases, replacement
moves only `bootstrap`, updates the installation record and retires the exact
old application pointer. The stable launcher, service registration and all data
roots remain unchanged. Corrupt old package bytes and pointer JSON may be kept
as inert restoration data; they are never treated as proof of a usable version.
Rollback restores only those exact software bindings, with the service stopped,
and refuses changed work, service identity or a newer pointer. Linux/WSL expose
this explicit path as `--repair`, and uncertain setup restoration as
`--restore-previous`. A native Mac client must offer the same existing
discover/prepare/activate/observe/rollback actions before claiming this UX.

**December 10 direction: one selection and one restart for ordinary POSIX app updates.**
A qualified application stays in its immutable generation folder. Before selecting
it, the update owner verifies its installed package and graph and asks the actual
stable bootstrap to read the exact candidate. It then atomically changes the
existing application pointer, restarts through the normal service owner once,
and confirms the exact successor through authenticated readiness. Later updates
use that same launcher and selection owner. A selected generation is a normal
installed application, not an unfinished installation.

There is no routine copy back into the stable program folder, second restart,
or same-version UV reinstall. A failed candidate check before selection leaves
the current application unchanged and usable. An interrupted atomic selection
keeps its existing replacement/restart record until the exact outcome is known;
it never fabricates a success or replays user work. Application and component
updates move forward; they offer no earlier-version rollback or downgrade action
and retain no dedicated prior-version copy.

Normal retention keeps the bootstrap, serving/selected payloads, in-progress
operations and packages still referenced by work, and removes other verified
unused payloads. Old conversation history is not a reason to replace or retain
software; an actual saved continuation may retain its exact runtime for later
use without blocking selection of the new app.

Only current execution or an actual resource dependency can hold replacement.
Restored operation records keep their original outcomes without becoming current
activity. The existing operation owner checks and holds the original and current
native writer identities at final admission; a live writer still waits, while an
old unknown outcome alone does not require another recovery step.

Bootstrap compatibility remains a real requirement. A candidate the actual
installed reader cannot verify is refused before selection. An installer repairs
or updates the bootstrap when its reader, launcher or security dependencies need
a change; merely differing from the app version is not such a requirement. The
current stable launcher still uses its installed Python package, so this direction
does not make those dependencies permanent or exempt them from security updates.
Explicit installer repair retains its stopped-service consistency transaction.
Windows keeps its separately qualified outside-Job launcher replacement and
partial-file-operation restoration until its transition is qualified separately.
That restoration repairs an incomplete swap; it is not a version-choice feature.

Older unfinished stable-copy and UV-settlement records remain readable. Their
exact authenticated successor can acknowledge completion, and explicit repair
can restore an interrupted filesystem transaction's software bindings without
restoring chats or settings. No new routine settlement is created. The Setup
journal retains its shared 8 MiB read/write budget and installation records their
1 MiB limit; old evidence is neither truncated nor reclassified.

A later supported repair can also supersede an older pending app restart. The
readiness owner verifies the exact installed release's public delivery, package
graph, import probe and authenticated listener before retiring that wait. For a
split release it compares the immutable public recipe with the serving recipe,
not today's channel selection or a legacy complete ZIP. The earlier attempt stays
failed in history; an uncertain replacement or requested feature remains fenced.
The readiness owner's exact reconciliation keeps that earlier failure covered
after later installations. Its historical coverage does not verify the newly
running application or replace current component proof. New failures and pending
or uncertain operations retain their own attention and recovery requirements.

POSIX script installations with a compatible generation reader likewise keep
their qualified UV environment at its original path. Installed virtual
environments are never moved or copied to another prefix. Older readers retain
the existing explicit installation transition; unsupported launchers cannot be
made compatible by a version label or a public channel listing.

Historical chats retain their original canonical workspace/session addresses even
when a workspace folder has been removed. After revalidating the private saved
snapshot, migration acquires Foundation's normal leases through `from_identity`
with the original ownership and shared-home roots. It never recreates a workspace,
skips a chat's lease or redirects its transfer fence to Setup's temporary home.
An invalid/redirected address, live lease or transfer fence still refuses the
change; rollback uses the same rule and never rewrites history.

For a recognized idle script host, the explicit Update action records its pause
intent and asks the original service's normal stop owner to shut it down. That
owner fences host admission and preserves durable work. Setup checks the exact
registration and saved state before the call, then confirms stopped state and
absence of live worker leases before replacement. Discovery never stops a host.
New or active work, configuration, Stop or queue changes refuse the old
preparation. A known pre-effect refusal reports `waiting` and `canActivate: true`;
Continue rechecks the original operation. An uncertain stop or a process lost
during preparation/activation/start is unknown, with no automatic replay after
reopening Setup.

Native Windows Setup performs this pause only after the person accepts Install
for a recognized script installation. It uses the original Task Scheduler XML
and private runner identity with the existing normal stop owner, then repeats
discovery and acquires the stopped host's normal repair and ownership locks.
Its initial database snapshot runs while that host is still writing: dedicated
metadata handles retain the privately checked SQLite, WAL and shared-memory
files without denying those writes, while refusing file or ancestor replacement.
A read-only SQLite transaction owns the consistent view of saved work. The
generic private-file byte reader keeps its stricter sharing rule; the installer
does not copy the history database or stop the host to make discovery succeed.
These checks are not an atomic idle fence: work or intent that changes during
shutdown refuses replacement. An early phase in the existing
`consumer-adoption-operation.json` records the stop before its effect. Setup
retains that program folder on failure, and reopening it observes the same
operation before offering recovery. A failure with a retained pause/adoption
operation says Amplifier may be paused and points to recovery; it must not claim
that nothing changed. Recovery releases an early pause only after
the unchanged original is confirmed stopped; it never repeats stop or starts
either host. Installation leaves the host stopped until the person chooses Start.

The native Setup parent delegates replacement of only `consumer-install.json`
to that canonical adoption child. It validates and releases that exact private
file's immutable handle for the child's compare-and-replace and rollback, then
opens and validates the current named private file before continuing. Directory,
executable and archive pins stay held; no retained handle gains DELETE sharing.
A missing, linked or untrusted replacement leaves the parent unusable for further
effects. If the child fails and revalidation also fails, both errors are retained.
The recovery window separately validates and pins its existing private log for
append, uses distinct private child diagnostics, and allows the already-validated
root's ordinary entry writes only for the explicitly chosen rollback. Its
directory pin still refuses replacement or deletion of the root itself.

An omitted startup choice during migration preserves the discovery observation:
an already stopped host stays stopped. A successful no-start migration is
`installed`, not `ready`. Setup can offer **Start Amplifier** as a separate explicit
action through the verified installed launcher's ordinary service owner. Passive
discovery and progress checks never start it. Existing service registration and
environment are preserved on Start rather than rebuilt from Setup's PATH.

Ready requires the installed owner's authenticated health and matching identity;
service registration or an HTTP response alone is insufficient. Browser trust and
an actual model response are separate checks. Rollback preserves later work and
restores only exact unchanged old bindings while stopped. It never restores an old
database or starts either version implicitly.

Before native browser-trust consent, `local-browser-trust` takes the verified
installed `root` and `home`, exact `origin`, and uppercase colon-separated
SHA-256 DER fingerprints (`caFingerprint` and `leafFingerprint`). This read-only setup
action observes through the verified installed launcher and checks the same
ready, authenticated service, saved consumer identity, certificate/key validity,
and critical CA name constraints restricted to localhost, its own stable name,
and the two loopback addresses. It repeats the material and binding reads around
that observation. A successful response binds the same root, home, origin and
fingerprints, plus the saved installation UUID, stable name, port and
`trust: "not_requested"`. Recognized failures also carry `action:
"local-browser-trust"`, `ok: false` and `trust: "not_requested"`, with a nonzero
command exit; an unknown action or absent module cannot pass packaging admission.
The native client still owns consent, trust-store changes,
browser verification and recovery. This action never accepts a remote connection
offer, starts a host, regenerates TLS or changes trust.

## Acceptance and independent publication

Each platform records the exact application/producer revisions and original
payload hashes. Required journeys are a fresh install and a real prior public
script install followed by Setup, with a retained synthetic chat, held input,
Stop/configuration/TLS checks, a successful explicit model turn and the normal
update path. A fixture-shaped old folder is not evidence of script migration.
Actual installer UI and real-provider checks remain distinct from synthetic
native fixtures. Preserve failed attempts and cleanup outcomes.

A Windows Setup compiler correction can use `consumer-windows-setup.yml` with
the exact successful original host run, attempt, producer source and transport
digest. It verifies that original package, then uses `build-packaged` to compile
only the command and Setup around the unchanged archive. The new Setup has its
own compiler-source receipt and fresh Defender scan; the original host, frozen
dependencies, graph and worker evidence remain unchanged. Select that separate
run as `hosts[].setup` alongside the original `hosts[].host` in the maintained
release handoff. Their sources may differ; the application revision and runtime
ZIP/manifest must not. This does not create another application version or
qualify actual installation. Publish Setup and readiness only after the affected
real installation journey passes. Already staged runtime assets must match;
the publisher never replaces them.

The manual `consumer-windows-acceptance.yml` sealed-worker-only route diagnoses
an original package-only worker failure without rebuilding its payload. This is
a narrow adaptation of that retained-artifact workflow at `dc714c470`; unrelated
older installation and scan-refresh modes are not imported. The caller pins the
run, attempt, source and transport digest. Admission requires the original seal
to have passed, exactly the isolated worker step to have failed, installed cases
to have stayed skipped, and owned processes/firewall rules to have settled.
Canonical graph, archive, compiler-source and Defender verification still run.
The new result names the unchanged bytes and leaves the original failure intact;
it is neither public installer acceptance nor a successful original producer.

Only this synthetic child opts into bounded output diagnostics. Records contain
stream lengths/digests, known source traceback frames, builtin exception classes
and numeric error codes. Raw output, paths outside known source, exception prose,
locals and environment values are not retained. Other private fixture commands
keep their existing output policy. Process containment and firewall cleanup are
unchanged even when the child fails before writing its first-chat result.

For an explicitly authorized accelerated release, the publisher records any
narrower delivery scope, reused unchanged evidence and the owner of deferred
journeys. For example, a repair may ship after actual install-over acceptance
while a separate fresh-device check continues. Availability must name that limit;
it never turns an unrun fresh install, managed-device test or older-version
migration into a pass. Follow the [parallel release steps](../validation/release-qualification.md#publish-platforms-in-parallel).

Publish each qualified platform independently under the ordinary
[delivery policy](../architecture/consumer-runtime.md#publish-platforms-independently).
The public package, platform payload, installer UI, installed update and model
proofs have separate receipts. Complete sealed graph qualification covers included
Work modules; missing rows are not accepted as tests. Do not relabel published
assets or make another platform's readiness an incidental publication gate.
