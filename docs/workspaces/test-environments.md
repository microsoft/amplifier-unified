# Task test environments

Test environments are an explicitly enabled capability for a managed
Linux host. The workspace controls provide setup against an installed local
Docker or Incus service. They are not a required consumer installation path. The
adapter uses the maintained Digital Twin Universe Compose library in a managed Smart Tool
installation. It does not install Docker, change firmware, configure providers,
or author profiles with a model. Other platforms and a hosted runner are not
qualified by this implementation.

## Shared interface

### Sandbox provider

The same environment actions and resource ledger can use the included Sandbox
Computer library or an explicitly configured managed installation. This provider
is separate from Docker and Incus: existing resources retain their original
instance, owner, baseline and configuration. POSIX lifecycle operations and
direct commands call the installed public Python library in an isolated helper.
The adapter adds no manager, scheduler or registry. Passive setup/readiness reads do not initialize the library, probe an
engine, prepare an image or create a guest.

The application dependency lock and native runtime composition select and include
the library during installation or explicit Repair, including the offline
dependency closure. Ordinary startup, status reads and first use do not fetch or
prepare it. Missing or incompatible software calls for Repair. Package installation
does not establish engine access or baseline readiness. In Testing settings,
**Set up Sandbox** reuses an available prepared image or prepares the fixed
Ubuntu command image through Sandbox's public `source_onboard` owner. This
explicit action can download verified official media and the fixed offline
preparation seed into the library's private state directory. It uses a compatible
installed or included engine set; it does not install engines, change host
permissions, start a guest or call a model. Missing virtualization access or
other prerequisites remain visible instead of triggering system changes.

`testing.sandbox.read` stays passive. `testing.sandbox.check` explicitly inventories
engines and existing images without downloading. `testing.sandbox.setup` owns
preparation in the existing setup record and lock. If its result is interrupted,
**Continue setup** sends that same request again and observes the original source
operation. A pending import uses the library's reconciliation without repeating
the import. If the source owner confirms that no import was admitted in the same
original private registry, its ordinary operation can finish preparation using
the same ID and verified cached inputs. An interrupted initial availability
check can also continue before its first preparation. Missing or replaced state,
conflicting receipts and ambiguous imports remain unresolved; they are never
treated as proof that nothing happened. The original state directory, source
operation and included engine prefix stay bound across application updates.
Confirmed preparation refreshes the existing image chooser; it does not claim a
booted or ready guest. **Use this image** is the separate explicit selection for
future work. Docker/Incus selections and existing environments remain unchanged.
On Windows the same setup action only checks the existing desktop capability;
it does not download Ubuntu or create a desktop.

An operator can also provide an authorized prepared baseline and its existing
private state directory. The existing private `test-environments.json` selects
`backend: "sandbox"`, `enabled`, and a `sandbox` object containing `stateRoot`,
`baselineId`, `baselineRevision`, `name`, `location`, `retention`, `network`, and
`profile`. The labels name the environment and the local computer; they do not
select a remote transport. Omitting `installationId` and `commit` uses the included
library. Supplying both retains the existing independently managed Smart Tool
selection and its exact interpreter; introducing the included package never
retargets that selection.

An included-library configuration retains its supported public API family, not an
app Python path. The current compatible app manages the same instance after an
update, including stopped instances. The selected 0.21 patch family uses the same
adapter contract; exact package source remains dependency provenance. Sandbox's
[public reader](https://github.com/bkrabach/amplifier-smart-tool-sandbox/blob/431ee28417e9aa50a54bb676e1d53cc7ebb8ddb5/docs/maintenance.md#private-state-compatibility)
owns registry compatibility and refuses unknown state. No old app
generation is retained merely because it created an environment. Instance,
operation, owner, baseline, generation and unresolved-outcome checks remain in
force; a software update does not authorize recreation or replay. Explicit managed
tool installations retain their existing removal guards. Initial platform support
is the existing POSIX helper boundary; native Windows integration and remote
routing need their own qualification. No lazy bootstrap is provided.

Native Windows uses the same task resource and request owners with the included
library's disposable desktop API. Its configuration names
`kind: "windows-desktop"`, `stateRoot`, `memoryMb`, `name`, `location`,
`retention: "destroy"`, `network: "none"` and `profile: "installer"`.
It has no prepared baseline or generation and shares no folders, clipboard or
credentials. An explicit check reports the native client and edition; it cannot
claim that the Windows feature or an actual desktop is ready. Feature enablement
and any Windows restart remain the person's normal Windows setup.

The native library runs on the existing settled task thread. Its native command
owner already bounds calls and filters their environment. Another helper Job
would add a competing lifetime owner around a desktop that must survive command
completion, so this path does not use the POSIX command helper. The existing
portable private-file owner retains local records; it does not label a local
desktop as a remote machine.

The controls are Create, Open desktop, Inspect, and Close and discard. The latter
explicitly destroys the exact task-owned session, retaining the original request
and outcome. There is no retained Stop, resume, guest command/stdout, captured
baseline or file sharing on this path. A missing session is not a successful
old operation. After an interrupted launch, explicit inspection asks the tool for
that original operation; it never computes a private session identity or calls
start again. Source tests establish this mapping only. Native invocation,
interactive-account lifetime and the ordinary desktop journey remain subject to
the disposable Windows qualification before consumer delivery.

Use `workspace.environments.start` with `profileId: "sandbox"`. Its public
capability and resource say `sourceCopied: false`: this creates the selected
baseline without a Git copy or dependency preparation. Queued test presets and
Compose options remain Docker/Incus work. `execute` uses explicit `argv` and a
maximum 60-second timeout through the baseline's disclosed guest agent. The
agent's configured guest identity is unchanged; no host shell or credentials are
forwarded. Guest-file transfer, automatic output export and an embedded desktop
are not provided by this slice.

For a running, prepared offline Linux automation guest, an agent can instead
give `execute` an `objective`, such as “Check that the example program prints
hello.” This option uses the included library only. The guest stays offline.
The chat's selected AI connection receives the objective and excerpts from
guest commands and output. Normal model charges and activity reporting apply.
Use direct `argv` when output should stay out of these model calls.

The included task runner works on the existing environment thread. Its model
callback uses the chat worker without tools. No credentials enter the guest or
the task runner. The library checks the guest and its generation, records the
task and runs up to three steps with at most three guest commands each.
Completion includes a summary assessed by the model. A cancelled chat cannot
turn a late model reply into new work. Previously admitted guest commands can
still take effect. An uncertain command stops further execution in that guest.

Creation retains a stable acquire operation and resource-derived owner. Later
calls bind the same instance, baseline revision and generation. A duplicate
request returns its saved receipt; interruption or command timeout remains
unknown. Inspection cannot prove that an unknown guest command ended and never
clears that receipt. Normal stop remains available; it does not save memory or
silently force termination. Explicit removal requires a stopped, settled guest
and deletes only that instance through Sandbox's lifecycle API. Its disk is not
exported; the existing host-owned command output and receipts stay. Retained
environments are not automatically released on conversation Cancel.

Availability says **configured**, not Ready. A running process, observed guest
agent and display channel are distinct facts; none claims OS, application or
desktop readiness. Ordinary lists read only known instance IDs within the
existing requested resource page. Only explicit reconciliation after an
unconfirmed create consults the public Sandbox instance inventory, matching the
exact acquire operation and owner; that recovery pass grows with the provider's
retained instances and refuses more than 1,024 returned entries. It is not a
constant-time lookup or a polling path. Source-level controlled tests do not
qualify an actual guest journey; disposable provider checks remain required.

### Existing test providers

The user interface and agents call the same host actions:

| Action | Input and result |
| --- | --- |
| `workspace.environments.setup` | Existing backend choice and stable request identity; ordinary installed Smart Tool, daemon/Compose/image observation and private configuration. Incus keeps its separate offline probe. |
| `workspace.environments.setup.reconcile` | Passive inspection of the original setup and its retained effects. |
| `workspace.environments.setup.cleanup` | Remove only verified disposable resources from interrupted setup. |
| `workspace.environments.read` | Workspace and root conversation identity; bounded resources, availability, source location, current observation and retained results. |
| `workspace.environments.start` | Resource preset and optional trusted relative `composeFile`, `offline` and `preserveSource` choices plus stable `requestId`; immutable source snapshot and one owned environment. |
| `workspace.environments.execute` | Resource identity, exact revision, stable request identity and one of `command`, `argv` or `objective`. Commands return bounded output and exit details. Tasks return their identifier, outcome and counts, plus a summary on completion. |
| `workspace.environments.stop` | Resource identity, exact revision and stable request identity; observed stopping outcome with data retained. |
| `workspace.environments.exportArtifacts` | The same ownership and revision checks; a bounded verified `/artifacts` archive from a stopped environment, without executing commands, restarting or deleting it. |
| `workspace.environments.finishCleanup` | Exact stopped owner and prior failed cleanup identity; bounded complete archive preservation and confirmed cleanup without replaying the test or original request. |
| `workspace.environments.remove` | The same ownership and revision checks; selected artifacts and the source snapshot retained before observed teardown. Full guest source export is optional for new disposable Docker copies, unchanged for older owners. |

The resource ledger owns allocation identity and lifetime. The existing operation
request journal owns command admission and results. A duplicate request returns
its receipt. An interrupted or timed-out command remains uncertain and is never
automatically replayed. A read can observe containers without proving that an
earlier command finished. Stop of a conversation revokes agent approval; it does
not itself claim to stop an environment or cancel an in-container command.

A fresh execute request refused at the initial environment lock is a failed
admission, with `status: not-started`, `effectAdmitted: false` and code
`environment_lock_contended`. No command or cleanup starts, and the competing
resource's revision, pending operation and retained preparation remain unchanged.
Inspect that owner before choosing a new request; the refused request is not
replayed. This proof applies only to that new lock refusal. Earlier uncertain
receipts and failures after admission keep their existing meaning, even after
the environment is removed.

A returned `repository-source-changed` or `repository-file-unsupported` failure
during source preparation is a terminal failed check: no dependency preparation, guest launch or test command
started. Keep the source stable, or correct selected paths that are neither
regular files nor symlinks, and submit a **new** check explicitly; the failed
request is never replayed. Reconciliation can recognize an already-retired
allocation from its exact original failed receipt and private owner/backend
binding. This reports the historical no-launch result, not current physical
absence, and performs no cleanup. Missing or changed evidence, pending preparation,
admitted work and genuine unknown outcomes retain the existing recovery rules.

Manual operations serialize for each environment. Queued checks use durable
guest supervision: cancellation requests termination, host restarts observe the
same job, and cleanup waits for a confirmed terminal result. The manual execute
action retains its bounded synchronous semantics. See the
[managed runner contract](managed-test-runner.md) and [queued checks](../QUEUED-TESTS.md).

Routine testing in an already configured managed runner is authorized workspace
work. Snapshot, locked preparation, execution, evidence export and owned cleanup
do not require a separate `test_environments` approval, including in Ask when
needed mode. Ask-mode agents retain their current root execution binding. Full
mode also admits mounted native children, including nested, resumed and persistent
children, through their actual current assigned generation. Trusted system calls
name an explicit owning conversation; they do not invent a native actor or human
input. A system call carrying a native binding must validate it. Task assignment,
placement, owner and backend checks still apply. In Ask mode host setup uses a separate
`test_host_setup` grant. Operator-selected Full access already authorizes setup,
including native descendants and trusted system callers for an explicit owning
conversation. No browser, human input or new approval is needed.
Old test-only capability requests no longer create approval cards; stale cards
are retired without running their operations.

An admitted Full routine operation can outlive its originating turn. Before each
backend effect, it rechecks the captured Full revision, Stop boundary, placement
and canonical execution owner. Turning Full off and back on does not renew that
operation. The conversation and its canonical execution identity continue to own
the environment and request fingerprint. New Full requests separately retain the
actual origin, native principal when present, and assigned generation. A later
authorized child, root agent, system or UI caller can retrieve the exact original
receipt without changing that attribution or replaying the effect. Legacy request
fingerprints and receipts remain unchanged. Different arguments still require a
different request identity.

Passive removal inspection keeps its bounded, read-only ledger and cold-owner
metadata path. A current Full descendant may inspect its owning conversation's
resource; a trusted system may name that Full owner directly. These reads neither
hydrate cold history nor create requests or invoke the backend. Existing passive
root and UI reads remain available without admitting fresh work.

The action interface and durable ownership are independent of the DTU library.
The initial backend boundary is a host-owned `prepare/start/read/execute/stop/remove`
invocation with owner-derived paths, stable identities and bounded JSON receipts.
Only its private helper imports DTU. A future provider must implement that
boundary and qualify ownership, recovery, source fidelity and retention; exposing
a generic MCP endpoint is not an equivalent adapter.

## Profiles and limitations

The fixed Linux Python profile copies the task's actual Git working area into a
separate container volume. Snapshot provenance names its source and immutable
content. A private, durable readiness receipt binds successful source extraction
to that exact universe and snapshot digest. A running container without that
receipt remains unready for checks; inspection never repeats source extraction.
Stop and preservation before removal remain available for partial source copies.
Docker source archives are limited to 512 MiB and checked before dependency
preparation and guest admission. Archives up to 128 MiB use the supported file
upload; larger archives use the supported directory upload with parts no larger
than 64 MiB. The guest checks the complete archive size and SHA-256 before the
same confined extraction. These parts are transport data, never readiness proof.
Successful extraction removes guest transport scratch; the host's immutable
snapshot remains. Failed transfers retain source and partial guest data for
existing inspection and preservation, without automatically replaying launch.
Tracked files and nonignored untracked files are included; symlink text
is preserved without reading its targets; extraction refuses links that leave
the container working folder. Git credentials, repository hooks and
provider credentials are not forwarded. This is not a guarantee that source
files contain no secrets. No original source directory or Docker socket is
mounted into the container.

New Docker tests use ordinary networking unless `offline: true` is explicit.
The default Compose preset has no published ports and a read-only image,
four narrowly selected supervisor capabilities and limits for memory, CPU and
process count. Commands run as an unprivileged user; supervisor records are
private to root. Incus uses its separate unprivileged offline guest boundary.
Custom trusted Compose and app-preview may publish loopback ports and select
images/build contexts from copied source. They never implicitly inherit host
credentials, a Docker socket, writable original source, privileged services or
host namespaces. Container volumes do **not** have a host disk quota. The small Python profile
runs for up to five minutes without preparation. Python project and browser
presets provide larger workload budgets and automatically prepare their maintained
locked Python/Node/browser dependencies unless a custom `composeFile` explicitly
takes over setup. Normal networked commands remain available; the prepared venv,
Node/Chromium/X11 paths and execution contract are still provided for default
presets. Explicit Incus retains its locked,
networked preparation and offline execution. Remote Docker registration is
unsupported; a local preview URL is not remote routing qualification.

Test commands default to a private disposable `HOME` and `XDG_CACHE_HOME` under
`/tmp/unified-test`, created as the unprivileged workload user. They are outside
the retained source/results roots and can be recreated after a guest restart.
Docker's existing profile temporary-space limit applies; Incus uses its guest
temporary filesystem. Explicit command environment overrides remain available.
Keep useful reports, final patches and chosen build outputs in `/artifacts`
(`AMPLIFIER_TEST_ARTIFACTS`); keep package/browser caches, installed harnesses and
pytest temporary fixture trees outside it. New disposable Docker copies export
`/artifacts`; `preserveSource: true` additionally exports `/workspace`. Original
source archives, results and receipts remain. Existing owners retain both-root
preservation; no historical archive or failed receipt is deleted or reclassified.

New automatically prepared Docker `python-project` and `browser-test` environments
also provide a private **executable runtime workdir** for installed harnesses,
native-extension packages and executable test fixtures. Discover its exact path
from `executionContract.runtimeWorkdir.path` or `AMPLIFIER_TEST_RUNTIME`, not a
backend-private path or the source checkout. `/tmp` remains **noexec**; loading a
native library from an installation there can fail before test collection.
The workdir is a fixed tmpfs mount, owned by workload UID/GID 65534 with mode 0700,
`exec,nosuid,nodev`; the image root remains read-only and supervisor records remain
private. This intentionally permits **workload-owned code execution**, not host
access. Initialization verifies the mount, ownership, mode, flags and size before
publishing source readiness.

This does not add temporary storage. The saved Docker `tmpMiB` budget must be at
least 64 MiB: `floor(tmpMiB / 4)` remains at noexec `/tmp` (minimum 16 MiB), and
the remainder goes to executable runtime scratch (minimum 48 MiB). For the default
browser profile that is 256 + 768 MiB; Python project uses 128 + 384 MiB. Invalid
or undersized values fail before dependency build/guest launch. Shared memory and
the total memory limit are unchanged. The workdir is temporary for the container's
running lifetime, may be cleared on stop/restart, and is **never exported** by
source/artifact retention. Write only chosen reports/build outputs to `/artifacts`.
HOME/cache defaults remain under `/tmp/unified-test`; source checks still default
to `/workspace` with its existing `PYTHONPATH`.

For installed checks, create the harness under the discovered workdir, change
there before invoking it, unset `PYTHONPATH`, and verify actual installed import
origins. Use an explicit pytest `--basetemp` there when fixtures must execute code.
The runtime variable does not itself install packages or redirect caches, HOME,
pytest fixtures or source imports. This contract applies only when present in the
**owned prepared environment receipt**. Older environments, small Python,
app-preview, custom Compose, Incus and registered remote runners do not gain this
mount or variable. They keep their existing behavior; do not assume parity.
Focused synthetic source checks do not qualify an actual installed/native load;
that still needs a new owned Docker preparation and target-runtime check under
the ordinary capacity and delivery boundaries.
The ordinary manual `python-checks.yml` suite `prepared-runtime-native` exercises
`test_native_default_prepared_preset_runtime` on both maintained profiles, checking
native mapping of a copied existing CPython stdlib extension and refusal on noexec
`/tmp`. It uses product operation receipts, not a separate registration handshake;
it is not a substitute for the consumer's exact installed application campaign.

Stop retains containers and volumes. Remove requires observed stopped work and
successful bounded exports of the owner's selected roots; failed selected export
blocks destruction. Archives are retained without extraction on the host. Local
snapshots and receipts remain after removal. Owned dependency images and builders
must also be confirmed removed before their resource owner is retired.

If working-folder preservation fails, **Save artifact evidence** can retain
`/artifacts` independently for diagnosis. Recovery uses the original approved
backend, exact owner, stopped-state checks and immutable request receipts.
It does not mark the working folder preserved, retire ownership, retry the
failed check, or satisfy removal's selected-root preservation requirement.
For owners requiring both roots or full retention, those requirements remain;
new disposable Docker owners export the guest working folder only when selected.
Archive bytes, members, logical selected size, safe links and complete tar
termination remain bounded and verified. Incus still streams a bounded full
backup while selecting artifacts only; its input-size, free-space and deadline
limits remain in force. An oversized full backup can therefore still block
Incus artifact recovery. Uncertain exports are retained, never auto-replayed.

## Operator setup and upgrade retention

The supported setup action writes a private `test-environments.json` file in the app data home.
It identifies the installed Smart Tool source revision and local
Docker Unix endpoint. The default image is digest-pinned; trusted custom profiles
may select other images. Docker uses ordinary package updates for future work,
not per-operation runtime hashing or target-local certification. The app
reports disabled or unavailable when this setup is missing or does not match.
Setup downloads approved dependencies after an explicit user action, a scoped
`test_host_setup` agent grant, or standing Full access; ordinary inspection does
not prompt. Agent setup admission checks its real native binding, including a
delegated child's assigned generation. A trusted system can act for an explicit
Full conversation without inventing a native principal or human input.

Accepted Full setup and cleanup continue after the originating turn finishes.
They retain the existing captured access revision and Stop/placement boundary,
rechecking before effects and after final validation before saving the runner.
Revocation, including turning Full off and back on, does not renew accepted work.
An interrupted effect remains uncertain; it is not replayed.

The setup intent's conversation and workspace own its retained result. The
original actor and captured authority remain separate attribution. A later
authorized actor in that same Full conversation can inspect or clean up the
original setup, or explicitly publish its already verified candidate, without
impersonating the original child. The existing exact intent, backend identity,
resource ownership and readiness checks still apply. Reconciliation and cleanup
retain their own current actor; they do not replace the original setup actor.
Ask-mode setup actor checks are unchanged. Routine environment operations use the
shared resource and request ownership described above.

For an exact Docker backend on a fresh Amplifier installation, install the
Digital Twin Universe Smart Tool from its [public repository](https://github.com/microsoft/amplifier-smart-tool-digital-twin-universe)
before setting up local testing. For launch witnesses, select the
[0.6.12 release](https://github.com/microsoft/amplifier-smart-tool-digital-twin-universe/releases/tag/v0.6.12)
at source revision `2100c34600036680e9b5c8bf484da9c6f106a7e4`, with no optional
extras. Docker setup reuses the eligible installation; without one it installs
from the repository's `main` branch.

If local testing is already set up to follow a branch, use the normal Smart
Tool update for the selected runner and verify that the offered revision
includes witness support. A separately installed package or a repeat of setup
does not switch a ready runner. A runner pinned to an older revision stays on
that revision. Keep its original installation for existing environments.

Keep the exact managed core installation and configuration until all of its
owned environments have been removed. Managed uninstall and replacement refuse
to delete an installation with unresolved environment references. Changing the backend pin or endpoint does
not migrate existing resources. The initial adapter refuses to manage them under
a different configuration; operators must retain the approved implementation
needed for their recovery before upgrading. Source tests, controlled-backend
browser tests and real Docker qualification remain separate evidence.

## Finish incomplete cleanup

`workspace.environments.finishCleanup` is an explicit continuation of cleanup,
not a retry of the test. It takes the resource identity and revision, a new stable
request identity, and `previousRequestId` naming this owner's confirmed failure
before teardown. The prior receipt must explicitly record no removal effect,
and either the preservation or verification phase with a safe failure code
(including `preserving` / `retention_storage` when retention space was unavailable), or
the `preparing` phase and `cleanup_helper_not_started` code proving that no
cleanup helper started. Once `Popen` returns, a lost response or helper process
failure remains uncertain unless the new local Docker loaded-input gate
positively records a reaped, pre-permit refusal (`cleanup_loaded_inputs_refused`).
A local refusal before the new cleanup helper is invoked stays a failed request;
retained dependency preparation from an earlier start does not make it an unknown
removal. Known local refusal boundaries have bounded reason codes; arbitrary
exception details are not published. This does not settle any earlier UNKNOWN
receipt or change its ownership.
This adds no automatic replay or new automatic continuation.
Stopped inventory alone does not qualify. An unresolved removal or cleanup
executor, including an unbound journal entry, blocks a new destructive identity.
It uses the retained original backend configuration. The failed operation receipt,
test outcome and partial exports remain unchanged.

Prospective local Docker cleanup uses the retained Smart Tool interpreter, not
necessarily the serving application's Python. Its fixed launcher compiles the
exact captured worker and retention source buffers after comparing them with
members of the wheel selected for the serving installation. For a release, its
digest comes from the existing authenticated download and private qualification
receipt, never from action input, installed RECORD, a source stamp or prefix alone.
The host caches only immutable verified member bytes; it revalidates serving
eligibility for each invocation. The first capture streams the wheel once and
retains bounded selected ZIP reads, not a second wheel or dependency-closure scan.

An installed, stamped candidate can run local Docker cleanup before publication.
Start the test host with `amplifier-unified serve --candidate-wheel PATH SHA256`
using the wheel and checksum selected for that installation. The host checks the
installed revision and cleanup files, and captures the wheel members before
accepting requests. Chats use the ordinary environment actions.

The same live helper reports bounded payload-free readiness, then waits for a
nonce/lifecycle-bound permit. Before delivery the host durably records that permit
and rechecks authority, Stop, owner/revision, original receipt, source, backend and
executor after its waits. No preservation, backend import or operation payload
precedes the permit. A partial/lost permit delivery or subsequent helper failure
remains UNKNOWN, never automatically replayed. Readiness from an exited probe
cannot qualify another process.

`removal.read` can return the exact saved `loadedInputs` evidence for an original
remove or finishCleanup request without starting/importing a helper or consulting
the backend. It describes a historical retained permit, **not** current process
liveness, a dispatch acknowledgement or retroactive proof for older releases.
No source contents, operation payload, settings, environment variables or chat
content enter that evidence. The proof covers the two named app inputs only,
not Python, stdlib, DTU or other helper/dependency bytes. Local Docker cleanup
requires either the qualified release wheel or the launch-selected candidate; ordinary non-cleanup
actions are unchanged. Incus/common-loader and registered-runner cleanup retain
their existing routes and make no same-process loaded-input attestation claim.

One older returned failure has a separate, narrow qualification: Docker's
`export-too-large` receipt, containing the exact retained universe and source
snapshot. In the original helper this synchronous export rejection occurred
before destruction, reaped the copy process, and returned through the host's
drain-and-reap boundary. Timeout, restart-only, malformed, unbound and generic
UNKNOWN records do not qualify. The host also requires retained backend,
installation, launch, source and root-owner identities. It records the exact
original receipt digest and those bindings on the new cleanup continuation,
without rewriting the original UNKNOWN. Another unresolved removal still blocks
continuation. A passive read reports this qualification separately from current
physical state and continuation availability; it performs no backend action.

A genuinely interrupted local Docker removal can instead qualify a **new**
cleanup attempt from current observations. The old receipt remains UNKNOWN.
Under the existing exclusive environment lock, the host verifies the original
resource, owner, backend daemon, retained installation and source snapshot; proves
that no matching local helper or Docker child can still act; and observes every
original container in native exited state with no live PID, restart or removal
in progress. It repeats those checks at the effect boundary. Remote or otherwise
uninspectable executors, ambiguous native state, and unbound or still-running
removal requests remain held. Exact bound UNKNOWN receipts for this same owner
and resource remain unchanged and do not block that freshly qualified attempt.

The new request records its qualification and uses its own retention directory.
It must export and verify the current workspace and artifacts again before
teardown; an old export or missing helper file is not proof. A passive recovery
read can advertise `finishCleanup` as the action that performs this inspection,
but does not claim that the executor is settled or continuation is available.

A separate case is a guest whose successful removal is already committed while
only owned dependency preparation cleanup remains pending. The public `remove`
or `finishCleanup` action can finish that preparation through the original
request, not create another guest removal. Both the resource and original journal
receipt must retain matching guest completion, root/resource/backend/source
binding and physical identity. Current authority, Stop, revision and owner-lock
checks still apply. A `guestRemoved` flag without that evidence is insufficient.
This path updates the original cleanup result and never calls guest removal again.

The backend freshly verifies the stopped owner, saves both complete selected
filesystems, verifies their bytes and archive structure, rechecks ownership before
removal, and confirms physical absence afterward. The resource is released only
when guest removal and any dependency preparation cleanup are confirmed. A
missing or changed backend, foreign owner, running guest, insufficient storage or
incomplete export retains ownership and reports the phase that needs attention.

Archive-only retention preserves symbolic-link text and zero-length FIFO entries
as inert archive metadata, including those produced by test fixtures. It never
follows guest links, opens a FIFO, creates a special file, or extracts guest files
on the host. A FIFO entry with a nonzero declared size is rejected. Character and
block devices, sockets, unknown entry types and sparse entries remain unsupported.
Ordinary files-mode and artifact-only validation continue to reject FIFO entries.
These archives are marked `archiveOnly`; restoring them requires an isolated
environment and an explicit safe extraction policy. Member paths, duplicate and
ancestor conflicts, regular-file-only hard-link targets, member count, tar
termination, hashes and size limits remain verified. Nothing is silently omitted
from the selected filesystems.
Docker recovery bounds each selected archive to 4 GiB and reserves space for both
plus 1 GiB; Incus retains its 8 GiB input limit and a 4 GiB selected-content bound.
Files outside `/workspace` and `/artifacts` require the existing full Incus export.

Preservation and teardown have separately retained phase markers. A definitive
export/verification failure now reports a failed preservation phase with no
removal attempted, rather than suggesting a test command might still be running.
For newly queued checks, that known pre-teardown failure admits one separately
journaled cleanup continuation automatically. An unknown guest removal cannot
be replayed manually or automatically under a new identity. The workspace's **Preserve files and finish cleanup**
control and agents use the same action and authority boundary.


## Global queue and execution settings

Settings → Testing & resources → Test execution limits provides advanced defaults
for every workspace on this installation. These settings do not change other
installations' queues or replace shared machine admission budgets.

- Maximum pending checks defaults to 64 and counts all queued, starting, checking,
  stopping and removing jobs. Larger queues use rotating bounded cursor pages,
  with complete journal counts; old waiting jobs cannot hide later jobs.
- Default queue wait is 3,600 seconds. Zero keeps a request queued until Stop,
  cancellation, or its existing authority/source/backend binding no longer holds.
  Per-request `waitSeconds` may override this default, including zero.
- Each profile has CPU cores, total memory, process limit, default/maximum check
  time and dependency preparation time. Temporary-space and shared-memory sizing
  apply to Docker only. Incus currently uses operating-system mounts within its
  total memory limit; separate Incus tmpfs enforcement is not implemented here.
- Check and preparation durations must be positive. The default check duration
  cannot exceed its maximum. Dependency admission waiting and building share the
  saved preparation budget; metadata probes retain their short observation bounds.

Only newly accepted requests use changed resource and timing values. Each queued
job and environment saves its exact resource and timing snapshot; recovery and
cleanup retain the original backend and owner. Lowering queue depth never cancels
accepted work. Queue `expiresAt: null` means no waiting expiry; existing numeric
expiry receipts remain valid. Snapshot timing is separate from resource identity
and dependency recipe/cache identity, so a duration change does not invalidate a
prepared dependency recipe.

`testing.execution.read` is passive. `testing.execution.save` requires the global
`host_defaults` configuration authority and the current settings revision. Ordinary
workspace tests retain their existing task authority. Settings use a private,
atomic store; stale writes preserve the form draft, and an unknown save response
is reconciled by readback without repeating the mutation.

Numeric encoding bounds and existing metadata/archive/export protection remain
fixed. These controls do not delete retained source, evidence, or user data and do
not add automatic retention cleanup. The default is one active owned environment per root. Global work concurrency
settings can raise that ceiling for explicit independent checks or separately
identified manual environments. Physical backend and machine admission still apply.
All retained unknown owners count against capacity until exact cleanup or
reconciliation confirms release. Environment reads support offset/limit paging;
cleanup always names one exact resource and revision.

Environment inspection also recovers a held compute reservation when the original
native owner proves a stopped or absent environment **and** settled launch
admission. Local reads rotate one extra ownership probe through the requested
page. Existing host queue maintenance also rotates through up to 32 canonical
local allocation records, with at most one exact native ownership probe per
30-second pass. This reaches older owners without opening their chats; it does
not scan sessions or history, discover foreign machines, or inspect other
installations. Registered targets perform the same proof under their own owner
lock and release only their own machine reservation. Unknown launches, active
preparation, changed ownership and unavailable backends retain capacity. Merely
reporting `stopped` is insufficient.

A separate `reservationRecovery` observation is saved before release. The original
check, stop and cleanup receipts remain unchanged; freed CPU/memory does not mean
the check passed, files were preserved, or storage ownership was retired. Reads
never retry a test, stop a guest, or remove files. Retained older target controller
generations keep their existing behavior; inspection does not replace them or
redirect historical owners to a newer controller.


### Prepared execution contract

New prepared environments publish `executionContract` in the owned environment
result and in `/opt/unified-prepared/execution-contract.json`. Read it before
constructing a check. Python is on `PATH` and `AMPLIFIER_TEST_PYTHON` names the
actual interpreter; `AMPLIFIER_TEST_ARTIFACTS` is `/artifacts`. Do not assume a
`/workspace/.venv`. The copied source intentionally has no `.git`: the contract
records the original source HEAD, snapshot commit/tree and archive SHA-256 when
available. These identify the admitted snapshot, not later changes in the guest.

For a source with an explicit Python build backend, preparation resolves its
declared and dynamic wheel-build requirements in a separate build environment,
records the exact inventory, and checks prerequisites. It does not install them
into the locked test environment or perform an additional wheel build. The
advertised `pythonBuild.command` builds the current source offline with
`--no-isolation`, writing wheels under `/artifacts/dist`. Virtual Python projects
and Node-only projects explicitly report no Python build backend. A packaging
prerequisite rejection reports packaging unavailable with retained diagnostics;
the already prepared source-test environment remains usable. Cancellation,
timeouts and filesystem/helper failures are not converted into readiness.
The build environment has its own package and byte inventory. Changing build
requirements requires a new preparation; execution never fetches missing packages.
Git-dependent scripts must use the saved snapshot identity or a separately
approved repository-capable route; preparation does not fabricate Git history.

New prepared receipts also select complete archive-only custody on the first
ordinary removal. Both `/workspace` and `/artifacts` are bounded to 4 GiB per
selection and 300 seconds per export on Docker; the existing Incus input-stream
bound remains. This includes dependencies and unknown or modified files, rather
than discarding them to fit the library's smaller default export limit. Archives
are byte-verified, never extracted on the host, and ownership/stopped state is
rechecked before deletion. Insufficient disk space, invalid archives or an
uncertain removal retain the environment. Older receipts retain their original
policy and existing `finishCleanup` recovery path.

Routine queued checks may explicitly inherit the global Storage temporary-workspace
policy at submission. Their full local workspace export can expire only after
confirmed removal and the captured duration; initial source, results and receipts
stay. Manual environments, legacy records, `keepWorkspace` checks and uncertain
cleanup remain protected. See [temporary workspace retention](../STORAGE.md#temporary-queued-test-workspace-copies).

The signed-in user can stop and remove a registered environment from any chat. An agent with workspace-wide Full access can do the same for that workspace, and app-wide Full access covers this installation’s registered workspaces. Pass the resource’s original session and workspace identifiers. Its creation record stays with that chat, while the cleanup request records the acting chat.
