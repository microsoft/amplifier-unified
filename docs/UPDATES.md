# Updates

## Update policy contract — accepted direction

**Status:** user-directed product requirements, accepted November 9, 2026.
This section owns the intended update behavior for Amplifier, not a
system-wide agent preference. It is not a claim that every requirement is
implemented or qualified. The implementation descriptions below retain their
existing evidence boundaries; in particular, shared dependency batches and host
restart coordination do not yet establish all of the failure-isolation and
minimal-interruption promises here.

### One consumer maintenance experience

**December 3 direction — accepted; delivery remains incremental.** A ready
update has one in-app action. **Settings → Updates & repair** is the maintenance
location for the named installation. Native menus, tray/menu-bar entry, the web
client and shell commands observe the same selected operation; they do not
create competing update policies or file owners. Local presentation and a
remote host remain distinct named targets, not a claim that one click updates
every linked computer.

Under the saved automatic policy, apply an invisible change with no affected
work or presentation without asking. An explicit update proceeds directly when
affected work is absent or can continue unchanged. Prepare the exact compatible
pieces first; restart only what must change. Native-only replacement must not
use ordinary Quit-and-stop or stop unchanged host work. Preserve existing
windows, destinations, drafts and reading position; an app running only in the
tray/menu bar stays in the background. A real decision may badge the existing
entry, but routine background completion needs no notification.

When work cannot continue unchanged, offer **Cancel**, **Update when idle**,
and **Suspend and update** only when every affected owner supports durable
continuation. Waiting is an explicit, durable update intent: hold new affected
top-level work while allowing existing work, its answers and descendants to
finish. Closing the view does not cancel the wait. Cancelling that exact wait
releases only its own hold and defers that same prepared selection until a new
explicit update intent or a changed selection. It does not change automatic
preferences, cancel a conversation, unhold its queue, or erase uncertain effects.

Suspension uses the execution owner's actual safe boundary and continuation.
After verified successor health, resume only work suspended for this update.
Unsupported or unknown owners wait; forced termination is not suspension.
Chat Cancel, deliberate Stop and unresolved input keep their existing meaning.
The shell/headless path uses the same intents and results without a display,
hidden consent dialog or mandatory browser.

The installed launcher's `update --check` and `update` subcommands submit the
existing check or install action once to this installation's running service.
Their result distinguishes an accepted request from a completed update. Use
`service status --json` to read the update owner's current outcome, application
intent/result, selected channel and observed installed parts; this read does not
check for new releases or prepare anything. The service and bundled web interface
have one application version. A native viewer's version is reported by that
viewer, not inferred by the host.

On a Windows installation with an installed desktop app, that same Update also
captures the desktop target, channel and request. The existing update owner first
settles the matching service and its launcher, then prepares the desktop through
the normal Setup owner. Component checks cannot retarget that saved desktop
request, and an unrelated component failure does not block it. A service-only
installation never acquires a desktop app this way. An already-prepared idle
service update applies from the same ordinary Update action.

The native app observes the original request across the service restart and can
reopen once when its exact desktop stage is ready. Ready is not installed. If the
app is closed, or reopening is refused or cancelled, the prepared stage remains
for explicit **Reopen to finish** on the next launch. Draft, editor and sign-in
checks still run before native windows close. A lost initial command response is
never automatically replayed. These steps use the existing update state and Setup
stage/finish records; there is no second updater or command store.

`channel` reads the current channel and `channel recommended|preview|experimental`
saves it through the existing Settings action. The same current-operation rules
apply as in Settings. An unavailable service leads to the ordinary Start or Repair
path; these commands do not create a temporary host. A lost response is reported
as unconfirmed, with its request identity, and is never automatically resubmitted.
Command entry branding and the native installed-parts summary are separate parts
of the integrated installation transition; these subcommands alone do not qualify
that transition.

Keep application and bundled web source paired, qualify all declared application
targets before promotion, and reuse compatible unchanged native/runtime/installer
pieces. A single user experience is not a monolithic release. Broader native,
installer and tool coordination is qualified separately; an application-only
result must not claim every part of the installation is current.

The [consumer installation design](design/consumer-installation.md) owns entry
and recovery mechanics. The [product lifecycle contract](https://github.com/microsoft/amplifier/blob/main/docs/product/contracts/lifecycle.v1.md)
owns integrated native lifecycle promises; the existing agent continuation
owner remains responsible for pause/resume. These commitments introduce no
second scheduler, operation database or checkpoint store.

For example, if Amplifier is already current, two providers have newer commits on
`main`, and one provider fails installation, Update must still adopt the other
provider where compatible. It retains the failed provider's working version and
reports the partial result. A session already using the older provider may
finish its turn before adopting the new one.

### Independent application and component updates

**December 1 release-channel direction — accepted, implementation in progress:**
consumer installations follow **Recommended** by default. **Preview** receives
published packages after their declared post-publication checks pass;
**Experimental** receives each published candidate after required publication
checks. Promotion changes public selection metadata, never package bytes.
The selection binds the application and its supported runtime together.
Default component improvements may be published independently using the same app;
they follow the selected channel rather than resolving a newer unqualified branch
under a recommended app. Explicit custom sources, branches and pins remain user
choices and are not silently replaced.

**December 8 managed-device direction — accepted; delivery and native
qualification remain separate:** a packaged consumer installation must not need
a Python package server to install or update its supported components. Its
selected runtime contains the complete dependencies for its declared profiles,
providers and enabled behaviors. An explicit source or pin can use that runtime
only when the exact declaration and selected bytes are captured and verified.
Changing model settings alone does not require another dependency environment.

Custom **content** does not select an older executable environment. For a composed
installation, new chats keep the current packaged interpreter and providers.
Native composition may use selected local bundle content and exact, already
acquired shared-store Git content in a private per-chat snapshot. Source identity,
authored pins, namespace roots and content hashes remain bound to that snapshot;
there is no first-chat download, package build or mutable import overlay. Unused
registrations do not select a dependency graph. A source-less module
configuration override keeps the normal composed module source.

Content capture is not module qualification. Actual modules, including child and
lazy activation, still require package-purpose admission from the selected
runtime. An uncovered executable dependency refuses that chat explicitly; it
does not silently run an older provider or prevent independent packaged-base
status. Other chats and existing workers keep their own bindings. Missing content
is not fetched by this path. A private executable extension still needs a
separately qualified delivery; this content increment does not supply one.

When no qualified prebuilt runtime covers a retained execution, keep its
qualified working environment and report that a compatible component update is
unavailable. Do not silently resolve or build packages online, replace the
person's choices with defaults, or call their retained components current merely
because the app is current. Paused workers keep their recorded environments.
Application updates may proceed independently only through their existing
compatibility checks. Arbitrary and private extensions are not implicitly
included in public packages; an incomplete public subset cannot qualify the
person's complete configuration. The moving-source preparation rules below
continue to apply to nonpackaged/script installations.

Setup, updates and external repair share the same anonymous public HTTPS reader.
A missing or invalid channel is a failed check, never "up to date" or permission
to change channels. Changing channels preserves data and does not silently
downgrade. Repair preserves the saved channel unless the person changes it.
See [release channels and online installation](design/release-channels.md).

**December 10 direction: updates move forward.** Application, component and
Smart Tool updates do not offer an earlier-version rollback or downgrade action.
Verify the candidate before selecting it; a failed candidate check leaves the
current installation in place. Preserve an interrupted operation's evidence and
repair its actual incomplete change without presenting it as a successful update.

Ordinary POSIX application updates keep the qualified generation as their final
location, select it through the existing launcher and restart the service once.
There is no routine copy-back, second restart or dedicated previous-version
copy. The bootstrap, serving and selected applications, pending changes and
runtime files still referenced by work keep their actual lifetimes. Other proven
unused payloads are reclaimed, retaining their small diagnostic records.
Windows retains its separately qualified incomplete-swap consistency recovery;
that transaction is not an earlier-version choice. Component environments still
referenced by agents follow their separate retention owner.

Replacement and recovery use the verified current installation. Completed repair
and migration records remain inspectable history, never selectors for a later
update. External installation repair must preserve chats and settings and remain
usable without the application's updater.

- Update brings the application to the latest published Unified release when
  needed, and independently checks and advances managed components even when
  the application version is already current. Routine component advances must
  not require a change or release in the Unified repository.
- Git components default to `@main` unless installation or configuration selects
  another source or ref. A selected moving branch follows that branch; an
  explicit SHA or tag stays selected. Never silently replace a custom source,
  branch or pin with upstream `main`. Registry-distributed components retain
  their declared package channel and platform constraints.
- Locks and exact candidate revisions record what was installed for verification
  and retained work. They do not turn a configured moving ref into a permanent pin
  for later updates.

When configuration explicitly replaces a module's full commit pin with another
commit of the same repository and package, preparation replaces the old generated
retention entry in its new candidate. The actual selected manifest must declare
that module and agree with its configured commit, package and source identity.
Authored dependency constraints and resolver overrides still apply. Preparation
rechecks configuration, source and generation identity before qualification;
it never rewrites the serving generation or its qualification receipts.

### Explicit app-only requests and idle configuration holds

`updates.app` requests only application preparation and activation, including the
app package's qualified dependencies. It supersedes an older whole-install
continuation without changing automatic-update preferences, deleting prepared
components, or resolving uncertain effects. Its retained intent follows newer
app candidate selection, replacement and restart readiness. Verified app-only
readiness ends that request; it does not install components from the superseded
sequence. `updates.install` still requests the whole app → included → other
sequence. A later ordinary policy check can start a new update cycle.

An application check can discover a newer published app while a Smart Tool
with a known staged target is waiting to activate. An explicit app request
refreshes a missing selection. Install can prepare the newer app and still
waits for an idle host before replacement. The tool keeps its staged target,
its activation gate, and any existing failure receipts. An interrupted tool
stage with no known target keeps its existing handoff protection.

Normal app, component and Smart Tool updates do not require recovery of an idle
configuration error or adoption of saved configuration by an absent worker.
`configurationPending` and retained operation phases describe intent/evidence, not executing work.
For example, a lost native receipt can leave settings unresolved without keeping
the host on old software. The held conversation must have no mounted worker,
preparation, running turn or child work, executing refresh, unsettled management task or
runtime operation. Cancellation requested is not settled work. The app owner
rechecks held-owner, execution/native target and Stop bindings across validation
waits and holds the absent native writer boundary through activation. A changed
candidate or intent must be qualified again before replacement.

This is update quiescence, not configuration success or renewed configuration
authority: the original error, request, payload, settings, authority, attempts,
native seal and input fence remain unchanged. It never resumes, reconciles,
mounts, cancels or rewrites that operation, and does not enqueue target model
input. Missing, contradictory, partial or unknown historical evidence stays
unresolved; replacement does not upgrade it to a known outcome. Status reads do
not rescan native receipts or saved configuration to decide update quiescence.
All update paths use the same activity assessment, without classifying old
operations as legacy or modern. Component and tool activation retain their
runtime-lifecycle and admission locks; generation promotion keeps active workers
on their leased generation. Explicit user-only force-restart semantics are
unchanged. Real active work can still require waiting or deliberate interruption;
an idle recovery hold alone cannot.

At ordinary error settlement and startup, the configuration owner can observe
an authenticated terminal no-effect receipt for the exact native attempt without
renewing its permission. Startup holds exclusive absent-writer ownership, retains
the original request, attempts and history, and persists an old-input cutoff before
releasing that operation's local fence. It neither warms the old chat nor drains
its queued input. Missing, conflicting, partial and saved-but-unloaded outcomes
remain local fences; no consumer recovery action is required for an unrelated
update. This bookkeeping is not a prerequisite for updates or a second recovery
service.

### Partial failure does not abort independent progress

- A failed component update retains its last working version. Continue unrelated
  component updates, compatible application updates and their necessary restarts.
- Hold back only the components that actually require the failed component or
  must change together for compatibility. Do not activate an incompatible mixture
  or make one dependency conflict a global failure.
- Report updated, failed, dependency-held and awaiting-adoption components
  separately, including useful failure guidance. A partial result is not
  "everything is up to date"; successfully completed work is not rolled back
  merely because an independent component failed.

### Interrupt only the affected lifetime

**December 1 clarification — accepted direction, not yet delivered pause parity:**
prepare the exact update before requesting interruption. Keep the existing
independent component generations: a running agent can retain its leased runtime
while new work uses the promoted generation. When replacing a shared process
really requires interruption, the updater is a thin caller of the affected
agent instances' Pause/Resume capability. Each instance owns its checkpoint,
children and continuation; the updater must not invent a new prompt or inspect
private task/goal records to decide whether it may resume. Confirm the intended
replacement is healthy, then release those instances to resume. Discovery of
newer dependencies is another update, not a moving prerequisite for continuation.

Do not add a rolling-upgrade coordinator, second checkpoint store or universal
agent scheduler for this. Unsupported agents keep an explicit wait/cancel choice.
Current coordinated update behavior below remains implementation evidence until
the [native continuation replacement](design/agent-continuation.md) is qualified.

- Fetching, resolving and preparing updates must not require all sessions or the
  main service to be idle. Wait only where replacing an affected process or
  resource actually requires it.
- Component-only updates do not restart the main service unless its loaded code
  changes. Unrelated UX or service changes must not wait for unrelated sessions
  solely because they share an installation.
- Running sessions may retain their older component generation through the
  current turn. At a safe end-of-turn boundary, retire and restart the affected
  session worker to adopt the update while preserving its native history. New
  work can use the updated generation without waiting for every older worker.
- If the main service really needs replacement, coordinate only its affected
  lifetime and preserve unaffected work. Process-lifetime coupling that currently
  prevents this is an implementation gap, not permission to terminate active
  tools, ignore Stop, discard uncertain outcomes or replay input.
- Show preparation, pending adoption and verified running adoption distinctly.
  Downloaded or installed files alone do not establish that a session is using
  the new components.

## Partial source failure — bounded source-acquisition slice

This implements only the source-acquisition boundary of the accepted direction.
The focused synthetic qualification uses distinct local Git repositories, a
real qualified baseline, the ordinary manager/Collector/installer/freeze/profile
path, atomic promotion, a second branch advance and refusal. It uses
prepared/repacked dependencies and a no-model fixture provider; it is not public
registry provenance, native Windows or busy-worker qualification. Existing
worker adoption remains a separate qualified boundary. This does not complete
the broader failure-isolation and process-lifetime requirements.

This slice handles settled pre-install source acquisition failures: an eligible
source's availability lookup has a known, settled failure, or a legacy app-owned
Git cache fetch has exited with a known nonzero status. Retention requires a
verified working generation, matching source identity and exact revision, clean
owned copies and qualified package evidence. It does not treat a timeout,
cancellation, unsettled command or unknown write as a settled fetch failure.

For example, if fetching A's new source fails, keep verified A-old. If C-new
requires A-new, retain verified C-old as **dependency-held**. Independent B-new
can advance only if the resulting A-old/C-old/B-new union passes the ordinary
offered-profile dependency resolution, installed-source verification and runtime
qualification. There is one qualified union and one atomic generation promotion,
not independently promoted package fragments. All copies and packages of the
same repository/ref remain coupled; a successful sibling copy cannot silently
advance that identity around a failed copy.

The hold check includes every static optional dependency declared by a selected
changed root, because another selected root can enable that extra and an exact
source override must not erase its version constraint. This is deliberately
conservative: it can hold a source for an optional constraint without proving
that the extra is active. Dynamic required or optional dependency metadata
cannot establish independence and refuses before installation.

The retained revision is an exact candidate constraint. The configured moving
branch remains separate policy and is still followed by later update checks.
Retention does not replace a user's source, branch or pin, or turn a moving ref
into a permanent pin. Local edits, conflicting identities and missing verified
baselines remain protected.

Shared-store sources may retain their verified old binding after an availability
failure. A shared-store fetch failure does **not** establish the same settled
legacy-fetch boundary; an unknown store mutation fails closed. This slice does
not partition arbitrary resolver or installer conflicts, infer independence from
dynamic dependency metadata, or detach component work from a pending application
replacement or restart. Existing application, Smart Tool, activation and
unknown-operation guards still apply.

The public `componentResults` receipt reports each source ID, exact revision and
one of **failed**, **dependency-held**, **awaiting-adoption** or **updated**.
The UI resolves names from the public source inventory, including grouped members;
it does not expose private source URLs. Retained rows remain `check_failed`, with
`sourceUpdate` and sanitized detail distinguishing failure from dependency hold.
Promoted rows become `current` with `sourceUpdate: updated`. **Awaiting adoption**
is not promotion; **updated** confirms promotion for new work, not adoption by
every running worker. The existing worker-adoption status remains separate.

`includedCanProceed` permits an independent eligible installation despite included
source issues. It does not clear a pending replacement, restart or uncertain
operation, and does not make the failed tier “Up to date.” Neither a manual nor
an automatic Check retries unchanged retained failures. A deliberate Install
can request a new guarded attempt; a genuinely changed desired revision can
also make new work eligible.

Automatic availability freshness is not deliberate retry intent. Unchanged
retained outcomes survive later unrelated tier promotions through the existing
generation receipt and reverified source identities. A fresh unknown failure
cannot borrow an older settled outcome. Cancellation during later preparation
retains the inspection fence even if the visible diagnostic still names the
earlier fetch failure. The successor-host retirement rule below can release
that fence only with proof that the owning process has stopped. Changes to source identity, desired revision or relevant
configuration can make new work eligible; a retention-only status projection
does not.

## Application availability — bounded independence slice

Focused qualification exercises the actual manager, release-metadata parser,
local Git discovery, source copying, staging and activation-pointer behavior.
Worker validation is an explicit test seam, not installed-graph or native-worker
qualification. UI checks cover progress, pending-adoption controls and truthful
application guidance; synthetic owner state does not establish backend execution.
Publication and live adoption remain separate evidence.

A completed application availability check returning `current`, `check_failed`
or `release_channel_needed` permits the existing included-component check path.
Eligible components can prepare against the running application's declarations
without a successful release lookup. A known available application update still
uses the app-first path; other unknown application states do not grant permission
to proceed. Existing component source, selection, qualification and adoption
checks remain required.

The application keeps its own status and sanitized failure guidance. Component
progress and pending adoption remain visible, with duplicate installation controls
held while work is pending. A component operation failure takes priority over an
unavailable application check; completed component work does not make that check
successful or establish that the application is current. Historical failure
receipts remain unchanged. While components progress or are available, the app
check warning stays in the overall status even when Settings navigation collapses
the technical details. Once eligible component work is exhausted, a failed
application check remains actionable through **Check for updates**.

This slice does not detach work from a pending application replacement or restart,
partition arbitrary dependency or installer conflicts, or change process-lifetime
coupling. It does not weaken Stop, cancellation, uncertain-operation inspection
or unchanged-input retry guards. Application availability is not authorization to
repeat an unknown installation.

## Current implementation and operational behavior

Published updaters execute their own embedded health probe inside the candidate
environment. Upgrade qualification must therefore run an unchanged published
probe as well as the candidate's current probe. The retained fixture is the probe
of 0.137.5, the update floor below. It runs against built and downloaded release
wheels outside the checkout. Candidate failure still retains the running host.

### Update floor: 0.137.5

An installation older than 0.137.5 updates to 0.137.5 first. Every updater
before 0.137.5 finds its update through GitHub's "latest" marker, and so does
the `reset` command of those versions. The marker stays on v0.137.5 while
platforms are delivered independently. An updater from 0.137.5 on reads the bridge's catalogue
and goes to the newest release for its installation. So the oldest updater that
adopts a new release is the one of 0.137.5.

A release keeps what the 0.137.5 updater needs from a candidate. It does not
keep what only an older updater needs. Releases after 0.137.5 therefore do not
carry these three, which only updaters of 0.136.3 and earlier use:

- the import names `amplifier_ui_use` and `amplifier_module_tool_computer_use`,
  which their probe imports;
- the `native-desktop` and `managed-browser` extras, which they request. The
  0.137.5 updater does not carry either extra forward;
- the blank-browser check that they call in a candidate after installing
  `managed-browser`.

0.137.5 has all three, and its published files do not change. None of them
restored a retired control tool: Computers uses Amplifier Reach.

Records are a different matter. A qualification record that an older updater
wrote can name a retired extra, and such a record can remain on a PC. It stays
readable: comparison with current features leaves the two names out, and an
unknown extra or a changed source, artifact or dependency identity still fails
validation.

The floor has two limits:

- It holds while the marker stays on a release that has the three items above.
  A new complete bridge moves the marker. If that release lacks them, an
  installation of 0.136.3 or earlier cannot adopt it: its probe fails and the
  running host is retained. Such a bridge either takes the items from 0.137.5
  again, or states that those installations must be installed again.
- The script installer and a manual installation put the newest release over an
  older installation directly. They run no published updater's probe, so the
  floor does not apply to them.

The publisher guards the first limit. An ordinary release has
`independent_platforms = true` in the `[tool.amplifier.release]` table of
`pyproject.toml`. It is published with `latest=false` and never moves the
marker. Every other publication takes the marker when no newer stable release
is public. That is a complete release, which has every declared platform and
becomes the new bridge, and also a source that declares no native delivery.
`scripts/release.py publish` refuses such a publication unless the released
source records the decision for its own version in the same table:

```toml
latest_promotion = { "X.Y.Z" = "pre-floor-updaters-restored" }
```

There are two decisions:

- `pre-floor-updaters-restored`: the release has the three items again, and an
  unchanged probe of an updater before 0.137.5 passes against its wheel. Before
  the floor, the release checks ran the probe of 0.136.3 for that.
- `pre-floor-updaters-retired`: support for updaters before 0.137.5 has ended.
  An installation of 0.136.3 or earlier can then no longer update and has to
  be installed again; the notes of that release should say so.

The default is `latest_promotion = {}`, and a missing key means the same: no
release takes the marker. A decision is for one version. The decision of an
earlier bridge does not let a later release through, and an unknown value is
refused like a missing one. Record the decision in the reviewed change that
prepares the release. The refusal comes before the publisher creates the tag,
so nothing is published, and a later commit that records the decision can keep
the version.

The guard reads the record. It does not test that the items are back or that a
probe passed: the review of the change that records the decision does that. It
also does not act when a person moves the marker on GitHub by hand, or when a
tool other than `scripts/release.py publish` does.

Raising the floor needs the same proof for the new version: every older updater
reaches it first. It also needs that version's probe as the new frozen fixture,
and the new version in `UPDATE_FLOOR` of `scripts/release.py`, which the refusal
names.

### Packaged runtime source layout: compact roots on Windows only

A complete payload stores each runtime source below one of two roots (`#3230`):

| Build target | Default root | Reason |
| --- | --- | --- |
| `windows-*` | `runtime/<8-hex>` (compact) | The legacy root does not fit Windows MAX_PATH. |
| `linux-*`, `darwin-*` | `runtime/sources/<24-hex>` (legacy) | There is no path limit to meet, and every launcher reads it. |

`default_compact_roots(target)` in `scripts/consumer_runtime_sources.py` makes
this choice. `scripts/package_consumer_host.py --compact-roots` or
`--legacy-roots` replaces it for one build. A build stops when a source file or
folder is over the compact Windows budget (259 and 247 characters at the longest
installation folder). In the legacy layout, the extra 24 characters are not held
to that budget.

The layout is part of the runtime, not of the app. A release that reuses a
published runtime keeps that runtime's layout. Windows gets compact roots only
when its runtime is built again (`scripts/refresh_runtimes.py`).

#### Windows launchers before 0.145.31

Launchers of 0.145.31 and later read both roots. An earlier launcher reads only
the legacy root, even when the app version that it starts is newer. On Windows,
the launcher is `host` (or the script installation), and a launcher refresh
replaces `host` with the active app version. A PC whose launcher is still
earlier than 0.145.31 cannot use a compact payload:

- Amplifier refuses the payload before it waits for active work. It keeps the
  running app and the active work, and reports `native-installer-required`:
  run the Amplifier installer again. Chats and settings are kept.
- An app version without this early check also refuses the payload, but only
  after it waits for work, and its message does not name the installer.
- After the installer or a launcher refresh, the same compact update works.

A channel offers only its latest version, so such a PC gets no legacy release in
between. Name the installer step in the release note of the first compact
Windows runtime. To go back, make `default_compact_roots` return `False`, build
the Windows runtimes again and publish a newer version. Published releases do
not change, and every launcher that reads compact roots also reads legacy ones.

#### Linux and macOS

Keep Linux and macOS on the legacy root. No app update replaces their
`bootstrap/python`, so a compact payload would make every installation with a
launcher before 0.145.31 run the installer again.

The on-disk launcher must read a complete payload before Amplifier waits for
active work to finish. A packaged host always asks the launcher at staging. An
unpackaged host does the same for a composed payload. In these cases, staging
fails if Amplifier cannot locate the launcher or the launcher cannot read the
payload. The payload is not offered as ready. An unpackaged host does not ask at
staging for a payload that is not composed. It asks at activation, before the
wait. In each case, a refusal leaves active work running and the running app
unchanged. The launcher check runs again before the switch.

Available updates are listed immediately at the top of Settings. The application has its own card showing the installed version even before the first check, plus the latest published release after a successful check. The complete source inventory is behind **Show all sources**; failed checks are called out separately. Successfully installed application releases are removed from the pending count on restart. An installation newer than the published release is identified explicitly; application updates follow stable GitHub Releases, not every commit on main.

Automatic update checks default to every **4 hours**. Under **Update preferences**, choose every **1 hour**, **4 hours**, **8 hours**, or **daily**. Existing saved schedules remain unchanged on upgrade, including the previous daily default and older 6-hour or weekly choices. Older choices are shown with an explanation until replaced. Resetting app settings restores the 4-hour check interval while leaving automatic installation off.

A host start adds one check when its last check or attempt is **1 hour** old or
more. It asks again rather than reusing saved availability results, follows
**Keep Amplifier up to date**, interrupts no running work and retries no failed
installation. The first admitted check ends this start reason, including a
person's check, a component continuation or a failed check. A corrected clock
does not bring another start check. Other checks normally follow the chosen
interval, counted from the newest check or attempt.

An automatic application-channel check that cannot connect or times out keeps
the last known application and component results (or the initial unchecked
state), without a new error badge. Its `checkRetry` record retains the attempt
time, closed reason and retry time. The owner retries after **10 minutes**, using
a fresh lookup; continued outages repeat that bounded delay, and recovery clears
it. This does not claim that an unreachable channel is current. Manual
**Check for updates** ignores the retry delay and reports connection failures
immediately. Invalid channel responses and other failures still need attention.
An already-failed application check keeps its normal independent component
recovery path; this quiet shortcut does not hide an existing failure.
Automatic checks being off disables these timed retries too.

`UpdateManager.check_due` owns time-caused checks and the short offline retry.
Checks continuing an update sequence or responding to a changed selection have
their existing admission rules; pending activation or restart can still refuse
a check. An already-started sequence continues even when automatic checks are
off. When a sequence awaits its next component check and is not in error or
interrupted, the owner continues it before starting another time-caused check,
unless an earlier state such as a staged app or unresolved preparation owns the
pass.

Release qualification starts an ordinary worker from the installed candidate wheel in the prepared
conversation interpreter. It reopens a synthetic saved conversation using both current tool
registration and the older direct-registration contract. A local provider refuses all model
requests. A failed start or reopen stops publication before a tag is created.

On POSIX, ordinary application staging repeats the retained-registration check with an existing
prepared conversation interpreter before selecting the update. If the selected component generation
changes while the app waits, activation first qualifies the new pairing. An identical startup
failure on the current and candidate applications is recorded as an existing component problem so
an app repair can proceed. First setup and custom runtimes without the tested loop and context
continue with the ordinary application checks. The worker check uses a disposable local conversation.

Settings provides manual checks and installation. Scheduled checks run while the local host is open; this is not a separate OS daemon. The Settings icon shows an update indicator. These controls use the shared action registry; forced interruption requires an explicit user confirmation.

Application updates download the selected release's prebuilt wheel and checksum
manifest, verify the bytes and embedded source revision, and install that local
wheel in the existing private candidate environment. They do not build the UI
or require Node. Missing or inconsistent artifacts fail preparation without
replacing the running app; there is no silent fallback to building Git source.
The candidate retains its wheel URL, checksum and local input alongside the
existing qualification receipt. Installed metadata and the observed environment
bind that proof to the running app; a source stamp alone does not establish
artifact provenance or optional-feature eligibility.

A prepared app update that is waiting for active work continues checking the
published release channel at the configured automatic-check interval. **Check
for newer release** refreshes availability without installing or replacing the
qualified candidate. The existing installation request then prepares a strictly
newer published version in isolation; only successful validation replaces the
waiting candidate. Before an ordinary idle restart, the updater refreshes again
unless it has checked within the last minute. This final check belongs to the
already requested installation, even if periodic checks are disabled.

An unavailable release channel leaves the prepared update usable and shows a
nonfatal warning. A newer candidate that fails validation retains the earlier
receipt but stops automatic adoption until an explicit retry. Older metadata,
a moved tag at the same version, or a changed commit without a newer version
cannot replace a qualified candidate or discard a newer known target. The final
activation lock also rejects an obsolete candidate if a concurrent check found
a newer release while activation waited. These checks cannot guarantee knowledge
of a release published after the last lookup. An already started replacement or
restart, an explicit optional-feature selection, and a confirmed force restart
retain their exact target; none is silently retargeted.

Superseding a staged candidate does not delete its files during the check. The
application retention owner later reclaims proven unused payloads after its
process, selection and reference checks, keeping the small qualification and
failure records. A previous-version label alone does not retain a payload.

An explicit `updates.reconcileManualHandoff` verifies an already completed manual
Windows handoff after the exact retained pre-effect `restart-capability` refusal.
It is not automatic Windows activation or a historical restart acknowledgement.
The host independently verifies the current official release wheel, installed
payload, uv launcher, owner/data identity, dependencies/extras and pinned local
listener, then rechecks the pending tuple before retiring only that stale intent.
Missing proof, changed identity or any unfinished replacement remains a refusal.
The old candidate and failed attempt remain inspectable. Exact retries read
`manualHandoffResults`; interrupted verification is not replayed. This does not
grant optional-feature eligibility or promote an inactive component generation.

Before that explicit verification, a native Windows host already running at or
above its exact settled manual-refusal target retains that target across newer
release discovery (the same version must have the same revision). Newer release
availability stays visible, but does not supersede the target awaiting proof.
This is only a scheduling hold: it neither verifies adoption nor admits component
work. It does not recover an older target that was already superseded before this
behavior was installed, and does not retire a newer pending candidate.

When a qualified application update is waiting, expand **View active work** to
find **Force restart…**. Its confirmation explains that running chats, workers,
tools and calls will be interrupted, saved history and drafts are retained, and
interrupted work is not replayed automatically. An unresolved checkout handoff
is labeled separately: restarting does not reconcile it or clear its chat fence.
Ordinary automatic updates wait for idle work. An owner can explicitly request Pause
for supported execution as described below.

An unknown command outcome is not, by itself, work that a later update would
interrupt. Saved operation history does not become current activity when the
host restores it. The existing operation owner reports actual current workers,
preparation, callbacks and other live activity. Before app replacement it checks
native writer ownership for both the conversation's current identity and any
original operation identity, then holds those identities through final admission.
A live writer or an ownership check that cannot establish exclusion still waits;
an old receipt needs no historical-success or owner-ended reconstruction before
an unrelated update. Age is neither proof of activity nor proof of completion.
The journal, output, unknown outcome and unavailable controls remain unchanged,
and no input is replayed. Ordinary state publication reads the current activity
projection without scanning history or trying to settle old operations.

`updates.activation` describes the prepared app: `waiting` while work blocks it,
or `starting` when it can continue by itself. When no work runs, the update starts
by itself and the page offers no interruption. The saved phase stays `app-staged`
until the replacement marker is written. `updates.forceRestartTarget` stays in
the saved state in both cases, because `task.waitForUpdate` names it. Only the
bundled page's view omits it: when no work delays the update, and on Windows.

`updates.forceRestart` requires `confirm: true` and the exact
`hostInstanceId`, staged `revision`, `generation`, and `attemptId` from
`updates.forceRestartTarget`. Only user/UI origins may confirm; an agent cannot
supply its own confirmation. A changed host or candidate rejects the request
before effects. The action returns a request ID; a queued rejection is reported
in `updates.forceRestartResult` for that request, without an automatic retry.
Force is available only for an immutable qualified application generation, not
an in-place legacy installation or an ecosystem-only update. On Windows a forced
restart is not available. `update_restart.require` refuses it: at dispatch,
before the request is recorded, and again before activation reaches its own
Windows check. The update state stays as it is.

Candidate and serving-component validation still run. At final admission the
normal durable replacement fence blocks new work, then the owned runtime is
closed and checked for remaining workers, preparations or pending operations
before promotion. Failed interruption retains the fence and does not promote.
Promotion, installed-package verification, managed host restart and new-host
health confirmation use the normal update path. Remaining host services use
the normal graceful shutdown; no conversation input is replayed. A failed or
uncertain replacement remains fenced for inspection rather than reopening work.

Checks compare the actual commit in all eligible app-owned Foundation Git caches against their remote branches, including unregistered transitive modules and skill copies. Usage is a separate classification, never an eligibility gate: `usage: configured` has positive repository/ref evidence from default and saved-session bundle selections, known workspaces' existing settings, enabled app bundles, module source overrides or explicit Git inputs in module configuration (including skill sources). `usageEvidence` reports those categories without exposing workspace paths or private source URLs. Shared global, project, local and native-session settings use the same merge rules and session identity as runtime configuration, but checks never import settings, load keys or prepare bundles. Bundle aliases resolve through shared settings; retained registry entries are not selection authority or evidence of use. Different refs, including main and master, are never assumed equivalent.

Caches without that evidence have `usage: unknown`. They may be transitive dependencies, dependencies of local bundles, dynamically loaded skills, shared-session checkpoint selections, or old leftovers; none are declared unused. Their **Current**, **Update available**, **Check failed**, **Local changes**, or **Pinned** status remains independent and checks and eligible installations continue normally. The UI separates configured problems under **Needs attention** from **Other cached sources**. The latter shows counts by condition and its failures/local changes even with the full inventory collapsed; unknown updates remain in the installable list. All failures still contribute to attention. Usage reporting is not complete reachability analysis. Unknown or modified sources are retained. New component generations can adopt verified clean source copies into the shared store described below.

Shared remote/ref lookups join across application and worker checks, with bounded concurrency/timeouts. Sibling refs for the same repository use one Git request. Manual checks bypass saved availability results; automatic checks can reuse successful results within the configured interval. Credential/access identity changes invalidate reuse, and a failed fresh lookup invalidates its earlier success. A failed source stays **Check failed**, never **Current**, regardless of usage. Missing workspace directories retained for history are skipped without creating a warning; existing directories are checked even if a saved availability flag is stale. Unresolvable selected names or unreadable configuration produce a separate classification warning without hiding cache failures or blocking otherwise eligible updates. Installation checks source identity, revision and local changes again in staging, without gating on usage. Local edits and SHA/version pins are not automatically replaced. The check distinguishes real source edits from tracked Python bytecode rewritten on import and symlinks flattened by an earlier cache migration. Only verified generated changes are exempted; normalization happens in the isolated staging copy, never the active cache. Tracked source changes carry an explanatory diagnostic: builds can also modify tracked files, so their origin is not assumed to be a person. A version filename or generated-file comment alone never exempts an edit. The exact wiki-weaver version output is recognized only with its reviewed build-hook hash, matching build configuration, unchanged index and a consistent commit identity; unknown hooks and genuine edits remain protected. New migrations preserve symlinks. Missing, not-yet-prepared bundles are outside the cached-source inventory; their normal first preparation still resolves them through Foundation.

Installation stages changed source bindings and prepares the **currently offered app profiles** with the enabled app behaviors. Saved chats and historical workspace/bundle combinations do not expand this qualification set. A single dependency batch collects selected modules and bundle-root packages, resolves their union once in an isolated environment, freezes the graph, and mounts each offered profile in a fresh process. These checks deny approval requests, verify required host capabilities and absence of CLI libraries, and never execute a model turn. Module initialization hooks still run.

A component update qualifies the selected conversation profile, and a profile
with no provider cannot qualify. While the app's own profile is selected and no
AI connection is set up, the update owner starts no component candidate and
records no attempt. Settings says that components update after an AI connection
is set up, and that nothing failed. When the application release check failed,
the text says that instead of "nothing failed", and that the component update
waits for another reason. The published status is `waiting` with
`action: connect`; it requires no attention. This holds for the automatic update of a new
installation and for a person's own Update request, on every platform. The
update starts after the first connection: a connection changes the checked
configuration, so the owner checks once more and installs that checked
selection. An installation that never gets a connection never updates its
components; it also cannot hold a conversation. An application update does not
wait, and neither does a check that finds only Smart Tool updates. The other
tier is still checked after the included tier, so it waits behind an included
component update that waits.

The rule (`profile_catalog.connection`) reads the same global settings as the
stage, and it merges and drops provider rows by the same steps as composition
(`host.config.merge`, `host.config.provider_dropped`). It makes a claim only for the app's own
profiles from their own source with the app's own behaviors, which declare no
provider. A profile from another source, a bundle source override or another
app behavior can declare a provider itself: there the stage runs and the probe
decides. Its refusal of an incomplete selected profile carries a reason,
`ai-connection-needed` when only a provider is missing and the loop is
supported, and `incomplete-conversation-profile` otherwise.

Update health does not reclassify an earlier failure record. Releases before
this rule started the component update of a new installation by themselves and
recorded its refusal as a failed update. That record named no reason, and the
refusal covered every incomplete selected profile, so the record cannot prove
that only a connection was missing. It keeps its priority as component attention
until a later component update completes; a separate application success does
not resolve that attempt. The existing rule for an older failure covered by the
selected qualification then makes it history. While no AI connection is set up,
the record's text also names the missing connection,
because a retry cannot start without one; a record of `ai-connection-needed`
says that already. On such
an installation the person sets up an AI connection; the update then starts
when a component update is available
(by itself, or at the person's Update request when automatic installation is
off). A new installation never gets such a record, because no attempt starts.

The owner's pass and a person's Update request share one step for a selection
that changed after its check (`UpdateManager.install_checked`): the refusal
before anything is prepared leads to one new check, and that checked selection
is installed under the caller's own admission. A second refusal, and a check
that fails, are reported as before; nothing is repeated.

A new installation has a prepared worker environment and no component
generation until its first component update. Until then a conversation fetches
each declared source and installs its modules at its first use. A check there
does not offer that first use as an update. A declared source that nothing has
fetched yet is not listed "to install": the count would be withdrawn by the
next check. A module that a chat installed follows the branch of the binding
that the chat wrote below the data folder's `foundation/cache/.source-bindings`.
It is not a fixed version, and it starts no "Refresh included components"
update. A fetched source and an installed module are still checked like every
other component: when their branch has a newer revision, the check lists a
real update. The rule for an absent source holds only with a worker environment
and no selected generation; the rule for a module only with no selected
generation. A generation is immutable, so there an absent declared source stays
an update, and a module's branch comes only from that generation's own
bindings. With no worker environment the first component update still lists
the environment and every declared source. The bindings must name exactly one
ref for a module's source and commit; with none, or with two different refs,
the commit stays a fixed version as before.

The first real component update of such an installation makes its first
generation. Qualification asks the branch of each chat-installed module again.
A module at the head of its
branch is recorded with that branch. The sequence installs included components
first and checks the other components after that. So a chat-installed module of
the other components that is behind its branch is still behind when an update
of included components makes the first generation, and the existing rule
records it as a moved reference. The check of the other components follows as
the continuation of the same sequence. It lists the module's source as an
update, and that second update moves the module to its branch and records the
branch again. Such an installation therefore runs two component updates, one
after the other, where one was enough before this rule. Settings says "Updates
available" between them, not "You're up to date". A full check between the two
lists the moved reference as "Refresh included components"; that update settles
it in the same way. Before this rule a new installation ran one component
update after its first chat, also when no module was behind and nothing
changed. With this rule it runs none there.

A new installation with no AI connection waits for a connection only when a
check found a component update. When the check found none, Settings says that
the installation is up to date.

A proven catalog-data-only change reuses an already qualified runtime. This requires an exact tree comparison, an allowlisted data contract and unchanged app-profile inputs. Unknown files, code, dependency or profile changes take the qualification path. Failed qualification leaves the active pointer unchanged.

Qualified component generations use per-worker activation. Promotion atomically changes the generation selected by new starts. Running workers retain their source generation, environment and native writer, including while idle. The existing retirement handshake saves, rechecks pending work/resources and exits before releasing ownership. The next explicit work starts a fresh worker on the current generation and resumes native history. Active voice protects its worker. The updater does not interrupt a turn, automatically replay an operation, or add another checkpoint format. Application replacements, incompatible worker protocols and legacy generations retain the coordinated restart boundary.

Custom workspace/session dependency overrides qualify a separate environment on explicit execution, coalesced by effective configuration and source content. Browsing a chat does not prepare it. Identical qualified graphs share immutable environments; provider keys, connection IDs, model selection and prompt text do not define a dependency graph. Conflicting distribution sources in an offered union fail candidate qualification instead of silently choosing one. Local overrides retain their explicit source semantics.

The logical roles are candidate and current. Physical generations remain while live workers, saved continuations, custom profiles, recorded environments or explicit source references need them. Private worker leases protect admission and process lifetime. Cleanup retires only proven, unreferenced owned generations and environments; uncertain data and shared source objects are retained. A busy worker on one generation does not block cleanup of an unrelated unused generation. A previous-generation pointer alone is not a retention reason, and ordinary updates do not change the person's automatic-install preference.

If Git reports a missing file object while uv checks out a component, Unified retries once using a cache under its own data directory. After the candidate passes validation, later updates using the same original cache start with the recovered cache, including after a host restart. Existing installations remain usable throughout. If that private cache develops the same fault, Unified uses uv to clear it before retrying. Offline and explicit command-line cache selections keep their usual behavior.

Availability checks reuse a private inventory index, invalidated by generation, registry and configuration changes, with periodic full reconciliation. Remote-ref requests retain coalescing and bounded cached availability; a manual refresh refreshes remote availability. Every installation repeats exact source preflight, so cached availability cannot authorize overwriting an intervening local edit. Unified owns its registry, source store and runtimes. CLI caches and registries remain separate; shared settings, credentials and native projects/history authorities are unchanged.

Core follows published PyPI releases using the app's wheel-only policy. Foundation's host library, the streaming engine and loop-live track their configured `@main` sources. Provider/tool modules also follow their configured mutable sources. Candidate preparation resolves exact revisions in an isolated runtime and records them as validation evidence; these receipts do not replace branch-tracking configuration with commit pins. Activation still requires the candidate runtime checks described above. Application updates follow the selected public release channel and prepare an exact verified application generation. On POSIX, the stable launcher verifies and selects that generation, and the service restarts once on the same port, workspace and data directory. The qualified generation remains its final location; routine copy-back, UV reinstallation, a second restart and application downgrade are not part of the update. Referenced runtime files remain available to their work; ordinary retention removes other unused application copies. A true bootstrap compatibility or security change uses the installer owner. Existing interrupted replacement records still require their exact outcome to be established. Windows retains its separately qualified launcher transaction and incomplete-swap consistency recovery. A failed release check remains a failed check, never a claim that the app is current.

App-authored direct Git dependencies also retain their update policy independently
of frozen revisions. Before recording a new generation, an untyped Git requirement
must resolve unambiguously to a branch at the exact installed commit. For an older
generation whose app dependency was recorded as an unresolved full-SHA pin,
prospective checking additionally requires matching current and stored app
declarations, unchanged recorded manifest/lock/installed graph, and the exact
stored source identity and origin. A moving branch may now be newer than that
verified old installation; the ordinary checked-candidate resolution guard still
binds the next revision. This proof changes only the prospective inventory and
new candidate's policy, never the old generation's receipts. Explicit pins, tags
(including same-name branch/tag ambiguity), custom sources, local edits and
external resolver policy do not acquire branch authority from an `originalRef`
spelling or matching commit.

A provider module has one reference in the app's own files. A profile composes a
provider that has no source of its own from `amplifier_web/provider_sources.json`.
The worker environment declares the same repository in
`amplifier_web/runtime_deps/pyproject.toml`; a decision support pack adds rows
from `runtime_deps/features.toml`. A component update that prepares a worker
environment compares the two references of each provider that a profile
composes, and it refuses the update when they differ, also when both name the
same commit (`runtime_source_alignment.verify_checked_selection`, reason
`protected-runtime-source`). Releases 0.108.0 and 0.109.0 named a commit for the
OpenAI module in the list and the branch in the manifest. On an installation
whose "OpenAI API" connection takes its source from the list, no component
update that prepares a worker environment could complete. An installation whose
settings name the module's branch themselves was not affected: its profile does
not take that module's source from the list. Change the two files together;
`tests/test_provider_source_alignment.py` fails when they differ and names both.
A commit in both files does not repair an installed PC: a new candidate keeps
the reference that the installation already has
(`runtime_environment.augmented_manifest`), so the worker manifest's sources are
branches (`tests/test_standalone.py`). The list is also an input of the web
client: the selected client records its hash, and the built client holds its
text. A change of the list needs a client revision whose
`build-inputs.lock.json` has the new hash, that selection in
`components/web-client.source.json`, and the normal client build.

The worker's transitive Foundation override names the distribution without
independently declaring a URL/ref. The effective `tool.uv.sources` choice owns
that identity, including an installed fork or pin carried into a new candidate.
The naming hook is a separate distribution: sharing a repository does not make
its explicitly selected revision follow the Foundation root. Memory's existing
app-source override remains necessary for its old pinned-hook counterexample.
This removes a redundant policy declaration; the local resolver comparison also
honors the effective fork under the previous declaration, so it is not evidence
of the historical Mac resolver failure whose stderr was unavailable.

Local data: `updates/inventory.json` (private source details), `updates/releases/<id>/` (staged sources/configuration), `updates/active.json` (current selection), and per-generation runtime environments. Current, pending and referenced generations remain available for their work; unreferenced, verified owned generations and environments are reclaimed. Shared source objects are retained pending complete proof that no references remain. State shown to the UI/agent contains credential-safe source labels and commit IDs, not credential-bearing remote URLs.

A stage holds no copy of the app's own `config` or `routing` folder. `config`
holds the sign-in secrets and the TLS key of the installation, and a stage reads
neither folder: its settings and routing are in `shared-config`, with the
temporary copy of the keys file that the next paragraph describes.
An earlier version of the app made such copies. Idle maintenance removes the
entries `config` and `routing` from every stage that still has them, whether
the stage settled or failed, and at every age. It does that before it looks for
keys files (next paragraph), with the same admission: after an activation,
after a start of the app and then about each hour, never while an update
operation runs or waits, and not in the stage of an unresolved preparation.
This removal has its own bounds, and it changes no rule of a keys file. One
pass handles at most eight stages with such a copy and at most 64 entries
(files, links and folders): an entry that it removes, and an entry that it must
leave. A larger copy goes on when a later pass comes to its stage again, after
the other stages. An entry that cannot be removed stays, and a later pass tries
again: no update, retry or restore fails or waits because of it. A pass lists
each folder from its start again. So when the first 64 listed entries of a
folder all stay, the entries behind them stay too. A link is
never followed: an entry `config` or `routing` that is a link, a junction or no
folder stays, and a link inside a copy is removed as a link (on Windows it
stays). This removal reads the list of stages, and it looks at each stage, through
an open folder and not by a path: at a link or a junction that has the name of
the folder of the stages, or of a stage, it lists nothing and handles nothing.
On Windows a folder of a copy that another program has open in a way that does
not permit its deletion, for example as its working folder, stays with
everything below it until that program lets it go.

Component qualification uses a temporary `shared-config/keys.env` copy.
The manager removes only that file after qualification succeeds or a handled
preparation failure. Settings and routing stay. Cancellation keeps the copy.
Later activation qualification uses fresh credentials from the live
shared home, then removes the copy again unless interrupted. That qualification
never reads a copy that its refresh did not write: an old copy never stands in
for credentials that the person removed or changed. When the live shared home
has no keys file, the stage's copy is removed. When the refresh is refused for
any reason, the stage's copy is removed too, and the qualification runs without
a keys file in the stage; the refused refresh is not an update failure. When
the copy can be neither replaced nor removed, the qualification does not run.
No version is switched and no failed attempt is recorded; the page says "Update
needs attention" with the reason. The next activation request tries again (the
owner's pass does that by itself for a prepared update) and takes the text back
when the refusal is over. Its text also goes when a check for updates runs while
no update is prepared, or when a prepared app update starts to install.
A qualification that runs there and fails is recorded and shown like any other
failed update step; the old copy is gone then too.
Time alone does not repeat a qualification at activation that failed. The
update owner's pass runs it again for a prepared update only when something
that can change its result has changed: another prepared update, the runtime
settings or the component selection (the same witness that holds a failed
preparation), or the live keys file (its time and size; its content is not
read for this). An Install request of a person runs it again in every case.
So does the first pass after a start of the app: the hold is in memory and is
never saved. While the hold is in force the update stays prepared, the page
says "Update needs attention" with the failure, and the count of failed
attempts does not grow. As before, no check for updates runs while an update
is prepared. A refused keys refresh is not such a failure: the owner's pass
still tries that again by itself. It also ends a hold: a request that stops
at that refusal validated nothing, so the owner's pass comes back and
validates when the refusal is over.
Idle maintenance also scrubs at most eight stage copies per pass, even when
unused-code cleanup is off. A validated stage qualifies immediately. An
unvalidated stage that holds no `profile-attempt.json` qualifies only when both
its folder and `shared-config` are older than 24 hours and it is not an
unresolved preparation candidate.
A chat's own setup makes the same copy in a stage of its own and records the
attempt there in `profile-attempt.json`. When that preparation fails or is
stopped, it removes the copy itself; settings and routing stay. A successful
preparation keeps the copy for idle maintenance: its stage is validated. For an
unvalidated stage that holds such a record, idle maintenance goes by the record
alone, never by age. A record that says `failed` or `cancelled` qualifies
immediately, so a removal that was refused is tried again. Any other record
keeps the copy: age does not prove that the preparation ended. So an app that
ended during a preparation leaves a record that says `preparing`, and that
stage keeps its copy. So does a preparation that could neither record its end
nor remove its copy; its error says that the copy stays.
Unsafe paths or removal refusals keep the copy for a later pass.
Failed stage folders stay; this credential cleanup deletes no folder.

If a worker dependency resolves differently from the checked update, activation
stops. The diagnostic receipt identifies the component, checked/resolved commit
IDs when available, and which fields differ: repository, ref, subdirectory,
revision, or a missing Git source. It does not include the source URLs, ref values
or paths. A successful resolver command alone does not prove a matching candidate,
and this failure does not by itself prove that a remote branch moved.

Fresh worker preparation first collects the offered profiles without installing.
It aligns eligible candidate copies and bindings to their checked commits, then
composes a fresh batch and verifies its selected package identities before
installation. Explicit pins and local selections are not permission to refresh
their sources. Final installed-source verification remains mandatory; a failed
comparison reports bounded checked and observed commit IDs when available.

The Foundation package batch uses `uv pip install --no-sources` without
`--group`. Its source comparison therefore excludes contributor dependency
groups (including default/included groups and legacy uv dev dependencies) before
interpreting their pins, markers or extras. Project dependencies, optional
dependencies and explicit source restrictions still participate; no manifest or
checked selection is rewritten. Generic project sync/freeze policy keeps its
existing group rules.

Application activation verifies the running host, stable launcher and candidate
against the named installation. A development checkout or a different launcher
cannot replace another installed tool. Candidate and installed-package probes
use isolated Python imports, reject packages outside that environment, and
cannot validate a checkout from the launch directory or `PYTHONPATH`. POSIX
verifies the qualified generation before selecting it; Windows retains its
replacement checks and consistency recovery described below.

The restart helper uses the separate validated environment, and new work remains
blocked until restart. It preserves the effective bind addresses, public origins,
TLS certificate/key, session lifetime, port, workspace and data directory without
writing CLI overrides into saved server settings. The replacement host
acknowledges the pending restart only after an authenticated HTTP request to its
live listener confirms the expected version, exact installed source revision,
data directory identity and a different process instance. Package probes and
application construction alone cannot acknowledge a restart. Smart Tool servers
are reported disconnected after restart and can be reconnected explicitly.
Repeated installation requests reuse a pending validated generation. Cache
symlinks remain symlinks while staging; external workspace trees are not copied
into the update.

## Optional app features

When an older bootstrap requires reinstallation, the updater requests every
package in the qualified graph as well as constraining its source/version.
Constraints alone do not retain dependencies introduced by optional transitive
extras. Installed-graph verification still checks the exact qualified result.

Before replacing an active app installation, the updater durably records
`pendingReplacement`: the source process identity and exact qualified app,
optional extras and dependency digest. This marker closes admission independently
of the displayed error phase. Cancellation, failed replacement verification and
process exits retain it; a package appearing on disk cannot satisfy installation
or permit another feature request. Updates shows **Installation needs
verification** and disables additional installs while this outcome is unknown.
It does not show that warning for this host's running installation:
`updates.activation` is `installing` only while this process executes the exact
replacement attempt. The browser shows **Updating Amplifier** instead. The saved
marker and the complete state read by agents remain unchanged. The field is a
copy for readers and is never the evidence: the page's view and update health
also require that this process executes that attempt at this moment (a set in
memory that is never saved). The owner withdraws from that set first, before
any wait, when it ends. So an error, a cancellation, a restart handoff, a failed
state write or a cancelled cleanup each leave the marker with its warning, and
a new host or a restored state never inherits the claim.

On POSIX the installed candidate and its graph are verified before the atomic
application selection. If that check fails or is cancelled, the owner confirms
that the selection and replacement identity are unchanged before ending its hold.
The serving application remains usable; no earlier version is restored. A changed
selection or uncertain publication retains the existing interrupted-operation
fence. Once selection succeeds, the normal service restart and authenticated
successor acknowledgement complete the update; no post-boot copy or reinstall
follows it.

Windows retains its qualified failed-promotion consistency recovery. The
still-running host must prove its unchanged identity, previous interpreter,
isolated package/import probe, full installed component graph and optional
extras before restoring that transaction's exact prior launch pointer under the
pointer lock. Another promotion or changed bootstrap is never overwritten.
This repairs an incomplete replacement, not a deliberate version downgrade.
Original failure and qualification receipts remain; a failed or cancelled
recovery retains the work fence, and pointer restoration is neither installation
success nor permission to replay work.

Successful replacement verification atomically converts the marker to the normal
pending restart. If the process exits earlier, a healthy new host can reconcile a
complete marker only by proving the exact app source/revision, extras, dependency
graph and authenticated listener/data identity, and repeating the isolated
package/import verification in that new host's interpreter. The receipt and installed inventory are rechecked after the probe before work
resumes. This verification does not install packages or capture desktop content. The original process cannot
acknowledge its own in-place replacement. Repair a damaged installation to the
retained qualified candidate before restarting; no installer or task input is
automatically replayed. An older `activating` application receipt with missing or
invalid restart evidence stays blocked as unqualified replacement uncertainty.
It cannot be cleared by inferred success or package presence; incomplete evidence
requires operator qualification. Component activation does not repair app code.

## Computer support

Browser and desktop support is provided by Amplifier Reach. **Settings → Computers**
opens its setup and manages connections through its public interface. Unified no
longer installs the old `native-desktop` or `managed-browser` control features.
Ordinary app updates preserve unrelated selected extras and account configuration;
old feature-install receipts remain historical evidence, not a pending instruction
to reinstall the retired controller. Native distribution and Amplifier Reach share
the selected component's installation owner and preserve its identity and grants.
See [Computers](clients/computers.md) for setup and [its contract](../contracts/computers.v1.md)
for the replacement boundary.

## Publishing application releases

### Changelog and high-impact notices

Updates includes an offline changelog packaged from `amplifier_web/release-notes.json`. The full archive begins at 0.11.0 in Git and the immutable GitHub releases; earlier releases are not reconstructed. The packaged and cached changelog is a bounded displayed history: it retains every notice-bearing release, regardless of age, plus the newest 256 ordinary releases. It removes the oldest ordinary entries first if the unchanged 512-entry or 512,000-UTF-8-byte hard limit needs more room. This does not delete conversation history, published releases or notice acknowledgements.

Update checks fetch the same history from the exact published Git commit. Cached notes survive failed checks and restarts. For a duplicate version, the whole installed package entry still takes precedence over cached wording; superseded cached notices are not revived or combined with the installed entry. Fetched future entries retain the existing latest-version ceiling. After that merge, the shared retention rule protects notices before selecting ordinary entries; old cached ordinary entries cannot displace guidance.

Add an entry for every release with `version`, a concise `title`, a nonempty `changes` list, and `notices` (empty for ordinary changes). Add a notice for configuration migrations, compatibility changes, changes to existing workflows, or required action. Each notice needs a stable `id`, `title`, `detail` explaining the impact, and `action` explaining what to check or do. Do not use HTML or invent notices from commit titles. Retention selects complete records without rewriting their fields, notice identities, wording or `previousTitles` aliases. The full older ordinary history remains in Git and immutable GitHub releases.

The release owner follows the [version and notes checklist](validation/release-qualification.md#version-choice-and-release-notes), including maintenance-only releases. Historical omissions are backfilled under their actual release versions and delivered in the next package; published tags and assets remain immutable.

Updates shows a release summary above its actions without expanding a disclosure: the available release before installation, the update owner's exact target during preparation/restart, and the verified running release afterward. Newer discovery cannot relabel an in-flight target. While components finish, the app summary stays on the installed release; unknown target identity and missing notes are labeled rather than inferred. The summary uses the existing bounded release history and never marks high-impact notices read. Important changes and the full Changelog remain expandable below the actions, outside Advanced details. Ordinary release entries do not create attention badges. High-impact notices contribute to the shared Settings / Updates attention badges. `attention.read` marks the current notice wording reviewed across devices when its content is visible. Reviewing is acknowledgment, not confirmation that an action was performed, and never gates installation. Notices remain in history after review; changed wording becomes unread again. Fresh installations begin attention at their installed version, while older history remains browsable; legacy state without that boundary retains its existing notices.

The release validator requires an entry for the package version, rejects future or duplicate versions and malformed notices, and checks that the wheel and source archive contain the validated history. Release preparation and runtime merging use the same retention policy. All rows are validated before selection, including ordinary entries that would age out. The unchanged format supports up to 512 releases, five notices per release and 512,000 UTF-8 bytes, including serialization overhead. If protected notices alone cannot fit, or a newly prepared current release cannot fit beside them, the operation fails explicitly instead of dropping guidance or returning an empty-success history. Preparation fails before writing metadata. Oversized input histories likewise report a capacity error rather than silently clearing notices; missing or malformed history retains the damaged-app fallback. None of this marks a notice reviewed or changes its acknowledgement fingerprint.

The publisher generates GitHub release text from the current entry. Published tags and assets remain immutable. Historical immutable releases through 0.11.2 can still be rerun without a changelog; new releases require one.

### Release workflow

The **Publish application release** GitHub Actions workflow runs when the dedicated version owner `amplifier_web/__init__.py` changes on main, and can also be started manually on main. Dependency or release-tooling changes alone do not start publication. A release requires the same stable `X.Y.Z` version in `pyproject.toml` and `amplifier_web/__init__.py`, with the lockfile updated. Build the frontend and commit the resulting `amplifier_web/static` assets before merging; Git-based installs consume those checked-in files.

The workflow follows the [short publication graph](validation/release-qualification.md): one read-only runner prepares and qualifies the package, frontend and native runtime; an isolated write-enabled runner publishes. It verifies the wheel/source identity, canonical assets and required runtime behavior, then creates the immutable `vX.Y.Z` tag and a draft release, attaches both distributions and SHA-256 checksums, and publishes. One published-package smoke follows; broad verification runs nightly or by explicit request. Publication happens only after qualification and asset upload, so incomplete drafts are invisible to the updater. The workflow uses the repository's GitHub Actions token with contents-write permission; no additional provider credentials or paid model calls are needed.

Manual reruns can resume a draft and replace incomplete draft assets only when the selected commit exactly matches the existing tag's commit. A dispatch from a later commit with the same package version fails with instructions to increment the version; it never silently checks out the older release. A published release and its assets remain unchanged. Existing tags are never moved; a tag/package mismatch or conflicting remote revision fails the run. Releasing an older version does not replace a newer stable release as Latest. To ship additional code, increment the version and merge again.

Full private state backup and selected reset are available under Maintenance. Backups include credential files and are mode 0600, but are not encrypted. Reset previews its selected app-owned areas, requires typing RESET, makes a backup, and moves originals into a retained recovery directory; workspace and CLI files are untouched.


The source inventory groups matching repository/ref/current-revision/latest-revision/status/update-tier rows across source caches and worker packages. Source details retain package names, subdirectories, roles and usage evidence. Different branches, revisions, statuses and update tiers stay separate. All source lists sort alphabetically by their displayed name, with repository/ref/revision tie-breaks. Installation retains its private full inventory and updates every eligible cached copy or generation binding. Successful checks use compact inline status; failures include an explanatory notice.

Unread attention counts lead from Settings to Updates. Users and agents can mark items reviewed through `attention.read`; the underlying condition stays visible until resolved, and a new version or changed error becomes unread again.

Source classification recognizes local bundle files and directories in the standard
project `.amplifier/bundles` and shared user bundle folders, using the same lookup
as conversation preparation. Local bundles remain unknown for remote dependency
usage: checks do not execute them or guess their transitive includes. Historical
workspace entries without a resolved directory are retained but skipped during
source classification, just like directories that are no longer available.

Native history explicitly marked read-only (including worker and legacy session
identifiers) is not treated as resumable session configuration. Its history is
preserved, and its workspace settings are still checked. Classification reads a
detached selection snapshot outside the request thread, so large history catalogs
do not block chat or the update page while settings are inspected.


## Update diagnostics

Each application update has an attempt ID and separate receipts for candidate installation, candidate probe, installed-tool discovery, runtime shutdown, tool replacement, installed-package probe/version comparison, and restart. Ecosystem copying, fetching, checkout, compatibility probes and activation use the same receipt format. Failure history remains available independently of present installation health. Staging, checking, or dismissing a notice does not establish recovery. The user and agent read the same state.

The update owner publishes one derived `currentStatus` from its current operation,
desired sources and verified active generation. Earlier diagnostic failures are
history, not an independent health registry. A component failure predating the
selected graph's original qualification stays in history. Its old package names,
requested component list or missing display scope do not define what the current
installation needs. Current health comes from the current desired check and the
selected recorded/actual graph, lock, configuration and exact activation evidence.
This is one rule for all phases, whether the short completed-batch display still
holds the activation or has aged it out. It does not rewrite or resolve the old
attempt. A recorded package missing or changed in the actual installation, a
configuration/source mismatch, a newer failure, an incomplete desired check or
partial or uncertain activation remains a current limitation; an older record
alone cannot establish a present missing component.
A package that the generation's record does not name does not end the health
proof: a connection check can add one. A recorded package that is missing or
changed ends it. A preparation still compares the installed packages with the
record exactly.
After a switch to another generation, the owner publishes the new selection
before it has read that generation's proof. Until that read ends, the page shows
"Checking components" in place of a result from an earlier component failure
record; an error of the switch itself is shown at once. When the switch is
cancelled before it has published the result of that read, or its own error,
the update owner's next pass that no hold stops makes the read and
publishes what it found.
No installation or model call runs just to clear old attention.
An ordinary completed check describes what is currently installed and whether
an update remains available, including after an external installer replaces the
app. Current errors, requested feature changes and pending or uncertain effects
retain their own outcomes. Old failure records do not establish a current
problem, and a current healthy result does not rewrite those failed attempts.
Claims that the current app's restart was verified still require the saved
result's version and revision to match the running app. Intentional local source
changes remain protected customization rather than repair debt.
Unrelated application updates must not age the selected component activation out
of its proof. The existing fifty-event overview keeps that selection's original
successful activation event within the same bound. If an older overview already
lost it, the installed-proof reader may consume that exact original outcome from
the update owner's current or previous private journal. The owner writes that
event only after runtime promotion and installed-state publication. The reader
requires exact generation and attempt identities, qualification/selection/completion
ordering, and unchanged installed graph, lock, selection and configuration. It
refuses conflicting, incomplete or raced evidence. This proves completion, not
the missing batch's start or scope. No failure is reclassified as recovered.
A verified original event can reappear in the bounded overview, without writing
or reconstructing an original receipt. A selection change releases that retention.
If neither overview nor bounded journals retain valid original completion,
a matching selected graph is reported with activation verification unavailable,
not falsely healthy or a request to reinstall. Original failures stay in history with that neutral limitation.
Current operation errors remain actionable; settings revalidation uses a neutral
pending state. The normal headline contains the current outcome and useful next
action. Attempt identities, internal phases and historical failure details
belong in deliberate diagnostics. A missing older activation receipt alone
remains neutral, does not request reinstallation, and does not claim full
component verification.
If the selected installation's graph and lock still verify, and its activation
receipt verifies or is no longer kept, but its source-configuration key no
longer matches, that alone is no failure and requires nothing of the person.
A saved AI connection for all folders can give this
state: a second connection, a connection of another kind, or another order of
connections of different kinds changes the key; another model for the same
connection does not. A new app version that computes another key for the same
settings gives it too, and health cannot tell the two apart. So the text says
only that the record of the component check is not for the current settings.
After a save that moved `configurationRevision`, the next publication of
changes marks health for another read and wakes the update owner
(`UpdateManager.configuration_changed`). The owner makes that read in its
first pass that reaches it: `tick` returns before the
read while the outcome of a manual hand-over commit is not known, and while
`awaiting_restart()` holds. Until a health read for the new revision ends,
health gives "Checking current configuration" when the proof that it holds,
with this limit taken out, gives a quiet value (`projection`). When that
read finds this state, an earlier rule of `current()` can still decide the
value, for example an
operation that runs or waits, its current failure, a
listed update or a failed application check. When none does, and either the
check sequence is complete with the application current or a local source
change is listed, the value has the quiet status `unchecked`, with no
attention item for it, so the Settings entry gets no unread mark from it: "The components
need a new check for your current settings" / "The components that Amplifier
recorded are installed as recorded. Amplifier has no record that it checked
them with your current AI connections and other settings. A new AI connection
is one cause. The next update check looks for the components that your current
settings need. To check now, select Check for updates." The first sentence
speaks of the recorded components because the health proof accepts a package
that the record does not name. When no earlier rule decides and neither of
those two holds, the value is "Check for updates" / "The full desired
component state has not been checked.", also with the status `unchecked`. The
bundled page shows a quiet health value when no update operation runs or
waits; while one does, the page shows its own text of that operation. The
text of this state ends when a check lists an update, or when the settings
again have the key of the record. For the other key a check's
inventory adds the row "Qualify current component configuration", unless it
already lists a row for the worker environment; each such row is an update.
A health read is not an update check, and no rule for a check reads this
status. The text is the same with automatic checks on and off, and it promises
no result of the next check. It is not a renewed claim that an older source
conflict is occurring. On Windows the launcher step
(`windows_launcher_follow.project`) reads this status as a quiet one. With no
open launcher request, in the phases `waiting`, `ready`, `failed` and
`failed-unchanged` of that step, the published value holds the launcher's text
in place of this text, in the last three with its button; with no phase, and
in the phase `done`, this text stays.
Current failed or uncertain operations retain their priority independently of
historical failure records.
This explanatory proof cannot authorize partial-source retention or declare the
changed configuration qualified. No settings or qualification receipts are rewritten.
A new installation has no selected generation until its first component update.
When setup recorded the worker dependencies it installed, and no generation was
ever selected, health verifies the installed lock, manifest, recorded packages
and installer policy against that record, as a conversation-worker start does.
A complete check that finds nothing newer is then reported as up to date, in
words that name setup's record and do not call those components qualified.
Packages are compared by name, version and source; packages that a conversation
added after setup are not part of the record and are not compared. This record
never authorizes preparation. With a complete check that finds no remaining
desired change, the verified current inventory describes the current installed
state. History remains failed, and the status still names only setup's recorded
inventory, never profile qualification. Current errors, missing packages,
changed configuration and uncertain or pending effects retain their priority. It never describes a selected generation: a held setup
proof is checked against the generation pointer each time it is shown or
reported, so it ends when an activation writes the pointer, also when the
promotion after that write fails. A missing or changed record, and an
installation that went back from its first generation, keep the
incomplete-verification report.
An ordinary Check offers an included runtime qualification when app-level source
declarations differ, even if every Git branch is unchanged. Install still uses
the checked selection and existing unchanged-input, source-policy and activation
guards. A successful new qualification can establish current health; Check alone
does not prepare or activate it.

Preparation remembers its input witness and disposition independently of the
displayed application or Smart Tool batch. A settled failure performs no duplicate
copy, resolver or installer work for unchanged inputs. This includes failures
whose cause is unknown: an elapsed deadline or attempt counter does not prove
them transient. Changed source/configuration/application inputs or an explicit
Install request can re-evaluate through the existing install owner. Check is
availability discovery, not retry intent. Saved legacy backoff records retain
the same unchanged-input hold; no timer replays the whole failed preparation.
After a failed component preparation, Try update again checks sources again before
installing what the new check finds. If that check fails or finds nothing to
install, no installation starts. `updates.retryCheck.result` is `retried` (with
the ID of the component attempt that this request started), `not-started`
(checked, and no attempt started, for example while no AI connection is set up),
`other-update` (the request started an update of another kind first, for example
the application),
`nothing-to-install`, or `check-failed` (the new check ended with an error or
could not run). The page describes the outcome of that new request. It does not resurrect
an earlier failure as the current result when the new check finds nothing to
install.
Interrupted or unknown effects retain their separate inspection fence.
Pinned and exact checked-revision mismatches retain a typed source-policy reason
and sanitized package identity; they are not transient transport failures.
The preparation witness includes the canonical source-configuration key, checked
source rows, application version and active generation. It also includes complete
module settings/identities, overrides, configurator choices, routing/decision
configuration, effective active profile and the canonical offered-profile set
consumed by qualification. Environment values do not affect unrelated source-policy
holds. For an actual missing-environment failure, the qualification probe retains
only the encountered reference in a private candidate receipt, bound to that
candidate and attempt. This includes references authored inside bundles without
loading/composing those bundles on every tick. Retry checks only whether that
missing value is now available, using the same declared private path, key-file
parser and fresh-worker precedence as qualification. Absent, stale or malformed
evidence grants no retry; unknown outcomes still take precedence. No environment
value is persisted in this receipt or public diagnostics, and checking never
loads keys into the host process.
The dependency graph key alone omits values that can repair a failed profile.
It excludes the unrelated settings publication counter. Reading, ordinary rechecks and non-runtime preferences do not
authorize another identical preparation. Explicit retry still runs every guard.
A deliberate Install can still reconcile a recorded, settled candidate-only
snapshot copy in its owning host, with the same durable active pointer and no
activation or retained legacy rollback handoff. Later preparation has a stricter
host boundary:
new preparation proofs record the owning host instance and process ID. A
successor host can retire an interrupted `copy-only` or `preparing` candidate
only when the instance differs **and** a passive OS liveness check proves that
the recorded process has exited. A different instance ID, cancellation, an old
timestamp or a restart request alone is not proof. Permission errors, unknown
liveness and reused live PIDs keep the fence. On Windows this uses a passive
process handle, never `os.kill(pid, 0)`.

Both paths require the original candidate directory identity, byte-identical
active pointer, an exact interrupted preparation receipt, no current or legacy
previous selection of that candidate, and no pending handoff, activation or
retained legacy rollback events. Successor retirement may leave an unvalidated
`plan.json`, but never accepts `validated.json` (including a dangling link). Unknown boundaries and
older proofs without process ownership remain fenced for diagnostic review;
this is deliberately not an age-based migration or an instruction to edit
saved diagnostics. Same-host later preparation remains refused even if it was
cancelled, because its threads or helpers may still be settling.

Restart Amplifier normally, then choose **Check for updates**, and **Install**
after a fresh check offers an update. With automatic checks enabled, a successor
that verifies retirement runs a fresh check itself; automatic installation still
obeys the normal settings, desired-selection and admission guards. With automatic
checks off, Check remains the deliberate path; retiring the fence does not turn
those settings on. No old candidate is reused, resumed, activated or declared
successful. It stays inert for ordinary storage maintenance, and earlier failure
receipts remain history. Shared source reuse still passes its existing integrity
checks; retirement never rolls back or certifies earlier shared-store effects.
If ownership or another guard cannot be verified, retain the diagnostics for
review rather than resetting the installation or removing the fence by hand.
The unresolved component operation is retained separately from the current
diagnostic display batch; starting an app or tool batch cannot erase
its fence. Its exact interrupted receipt, not an unrelated latest event, anchors
reconciliation. Automatic waiting blocks component work only: health, storage,
worker adoption and independent app/tool owners can continue without clearing it.
These are preparation scheduling decisions, never authority to bypass source,
qualification, activation or restart guards.

The bundled client consumes that same current status for the headline and
action-required badge. It shows the installed version, the current operation or
available update, and a useful next action. A failed preparation can leave the
current installation healthy; a current failed update still explains what did
not finish. Historical failures do not override that status or require people
to review them one by one. Original events and any earlier review receipts stay
in deliberate diagnostics, without claiming that the old attempts succeeded.
Reading diagnostics or `attention.read` changes neither health nor update
admission. Pending replacement, restart, preparation and unknown effects retain
their existing owner checks; removing historical notices never removes those
protections.
Rendering performs no source scans or installation checks. The update owner
revalidates retained activation evidence on startup and relevant check/activation
boundaries; an unavailable proof is labeled rather than inferred. Application
readiness and pending replacement fences keep their existing exact-identity rules.
The missing-summary journal read is limited to two existing files, each at most
1,065,536 bytes and each event at most 65,536 bytes. Results, including absence,
are cached by selected generation/times, file identity/size/modification time and
relevant overview events. Reads verify stable file identities before and after;
unchanged observations do not rescan the journals. Browser publication and polling
use the held installed proof and never perform this read.

Release-note presentation distinguishes absent details from an empty history or a
failed refresh. A compact initial view has a five-second arrival grace, then says
that details have not arrived and points to the exact published release or reopening
Updates. It does not claim an outstanding network request, trigger an update, or
infer transport failure. Late valid details render without reload; a new release
target gets its own grace. Malformed detail and saved refresh warnings stay explicit.

The main update card identifies the current component batch and shows successful
configuration checks out of the total admitted for that attempt. Preparation and
compatibility have separate counters; failed checks do not count as completed.
Progress from another attempt is not displayed as current. A ready batch shows
the idle wait rather than continuing to say it is preparing.

Recently installed batches remain visible while a subsequent batch is prepared,
including when a new source revision was published during the previous batch.
This bounded history is recorded only after activation succeeds, not when
staging or validation finishes, and survives event-list eviction and reload.
Partial Smart Tool activation names only the tools that actually activated.
Rollback is a distinct operation, not installation of a failed candidate.
Cleanup cancellations retain the primary failure receipt; an independent
interruption still has its own receipt. These display changes do not alter
eligibility, installer concurrency, idle admission or automatic-update policy.

Receipts contain only a fixed set of operational facts: phase/status, correlation IDs, elapsed time, exit status, output byte counts, fixed error classifications and allowlisted probe results. Subprocess text, command arguments, workspace paths, source URLs, exception messages and environment variables are never included. Python probes return framed JSON, so unrelated startup messages cannot be mistaken for the package version. Missing imports, missing assets, package location checks, version mismatches, command failures and timeouts remain distinguishable.

Failed update commands also save a **host-local private explanation**, separately
from those receipts, in `updates/command-details/00.json` through `15.json` under
the app data folder. The application-install error identifies its slot. Match the
file's command and attempt IDs to the receipt: later failures reuse slots, so
an old receipt is not a promise that its explanation remains available. Files
are owner-private (0600 on POSIX, private data-root ACLs on Windows). Storage
failure does not replace the installer result or cause a retry.
`amplifier-unified doctor --verbose` identifies this folder locally, including
when a custom app data folder is selected; it does not read or print the excerpts.

These files contain at most two physical attempts, with best-effort redacted
stderr excerpts of at most 8 KiB each. URLs, paths, recognized credential lines
and their following text, known secret environment values and terminal escapes
are removed **before** excerpt truncation. Redaction is not a guarantee that
arbitrary installer prose is safe to share: review these files locally before
copying any text. They never enter app state, diagnostic capture destinations,
the support report or feedback by default. No new browser exposure is implied.
Both pipes are drained concurrently with bounded retained memory (16 MiB stdout,
128 KiB stderr); oversized stdout fails explicitly rather than returning corrupt
partial command data. Captured byte counts cover observed output, not just the
retained prefix; timeout/cancellation counts may be partial. Incomplete stderr
lines at the capture boundary are omitted. Truncation is explicit.

An allowed anonymous GitHub retry preserves the first failure and the second
attempt in order, including when the retry fails, times out or is cancelled.
Top-level command exit/count/duration facts still describe the final attempt;
each physical attempt has its own elapsed time.
Eligibility, the shared deadline, isolation, active-host retention and the
at-most-one anonymous retry rule are unchanged. These explanations do not infer
the cause of earlier installer failures whose stderr was discarded.

When the app diagnostic collector is available it owns durable storage and configured routing of these events. Otherwise the updater writes a private `updates/diagnostics.jsonl` fallback (0600), rotated at approximately 1MB with one previous file. App state retains the latest 50 events. There is no automatic replay after an interrupted install, paid call, or uncertain result. Historical failures without command receipts cannot be reconstructed from successful later probes; a successful retry does not establish the original cause.

## Managed restart handoff and recovery

For a systemd user service, the host queues `systemctl --user --no-block restart amplifier-unified.service`. Systemd owns the replacement process; Unified does not launch a second unmanaged host. A successful command response means the job was accepted, not that the new server is ready. If systemd terminates the requesting child before it receives that response, the request remains unconfirmed. The attempt ID, expected version/revision, and pending restart survive signals, cancellation, timeouts, and rejected requests. New work stays paused until a successor is verified. Genuine request rejection shows service-restart guidance and retains its diagnostic receipt.

Before a managed restart or service start/stop/restart, legacy generated Linux
units with no explicit kill policy receive `KillMode=mixed` and a private backup.
Systemd then signals the host first, allowing it to settle its workers through
the normal shutdown path; timeout escalation still covers the whole service.
The installed command, environment, data root and explicit operator policies
are preserved. A failed daemon reload prevents restart dispatch; retry reloads
the corrected unit without rewriting it or creating another backup. This does
not replay conversation inputs or clear genuine worker failures.

The successor makes a bounded local HTTP health check after startup. HTTPS checks pin the configured leaf certificate; they do not disable certificate verification or forward credentials through configured proxies. Only authenticated control requests receive the captured running Git revision and process identity. A wrong version, wrong revision, different server, missing provenance, or an unready listener never counts as success. Timeout/cancellation keeps the attempt available for diagnosis and later confirmation.

An older incomplete or malformed pending restart receipt is retired at startup instead of keeping updates and conversations paused forever. The active restart marker and stale pending application are cleared, a sanitized failed `restart-repair` diagnostic is recorded, and the interrupted restart remains explicitly unacknowledged: Unified does not infer success from a version-only receipt or probe it as though it were a complete handoff. Any unrelated pending ecosystem release is retained. A prior diagnostic failure remains the current failure record for review.

Older releases could report a failed `systemctl` command after an otherwise successful restart and erase the pending marker. The successor can reconcile that exact legacy state using its matching validated release receipt, successful replacement probe, and current HTTP health. It records `restart-reconcile`, retains the original failed command in history, and stops recommending another restart. This is current-health verification, not an invented historical `restart-ack`. Unrelated failures or mismatched installation identities are not cleared. This recovery also covers the first upgrade from an old process still running the faulty updater in memory.

Readiness confirms the exact running target, not that no newer release exists.
After a confirmed application restart, the existing application-first sequence
can continue with one fresh check and its original install intent. Check-only
use with automatic installation off remains an offer, and an app-only request
remains app-only. Older stable-copy restart records use this same continuation
only after their exact completion is confirmed; ordinary POSIX updates create
no such extra restart. A failed or uncertain restart does not continue the sequence.

Run `python scripts/test_systemd_update.py` to exercise the Linux handoff in a disposable Docker container. It requires privileged Linux-container support, publishes no host ports, and uses an isolated user service. Package staging is a local fixture; cgroup membership, systemctl requests, signals, replacement processes, HTTP readiness, rejection, and the historical outgoing updater are real. The managed-update CI workflow runs the same integration check.
# Selecting a maintenance release

The manual release workflow accepts an optional `release_revision`: the full
40-character SHA of a commit already merged into main. This allows a qualified
maintenance version to finish publication after main advances to the next
version. Branch names, abbreviated SHAs, unknown commits and unmerged commits
are refused. The selected commit supplies the version and is checked out before
all normal runtime, browser and package gates. Existing immutable tags cannot
be moved or reused for different source. Leaving the input blank keeps the
normal main-commit release behavior.


## Shared sources and incremental update preparation

Availability checks share a durable success cache and join identical in-flight
requests. Automatic checks may reuse results within the configured check interval;
manual checks fetch fresh upstream results. Cache identity includes the repository,
ref or package and an opaque access-context fingerprint. Failed fresh lookups
invalidate earlier successes. Git refs for the same repository are batched, registry
requests share a connection pool, and local checkout inspections use bounded
concurrency. New configuration still produces a new inventory; a cached availability
result never qualifies an installation.

With a compatible Foundation component, Unified supplies an application-owned
`AMPLIFIER_SOURCE_STORE`. Git bundles, module sources and Skills share one
read-only checkout per repository and exact commit. Each generation has its own
repository/ref binding; advancing `main` creates a new object and changes only
the unpublished generation's binding. Old readers keep their exact
objects. Different revisions and dependency environments still need separate
identities; this is not a mutable global latest checkout.

Legacy source adoption happens only in the unpublished staging copy. Every copy
of the same repository/ref is checked before adoption. Tracked changes, ignored
or untracked local files, external Git directories, conflicting revisions and
uncertain metadata prevent adoption for that identity. The serving and other
referenced copies remain intact. Foundation's file, HTTP, archive and non-opted-in Git
sources retain their existing behavior. Skills without the compatible Foundation
API retains its legacy resolver until both components are updated. Legacy skill
copies remain authoritative until staging adoption, and Skills keeps its existing
default `main` ref. Foundation's status API reads shared bindings without cloning.

Python build backends receive a separate writable source view. Builds of that
view are serialized; the canonical object never becomes an editable install.
uv remains responsible for wheel reuse and dependency resolution. Staging uses
filesystem copy-on-write when supported, with an ordinary-copy fallback and no
writable hardlinks.

Worker reuse requires the same complete installed graph, source content,
manifest, Python version, OS/architecture and unchanged lockfile. Each update
keeps separate source policy and qualification receipts. If an existing project
has changed, it is preserved and a new project is built; it is never repaired or
synced beneath readers. Recorded worker starts use `--no-sync`. Fresh generation
preparation and no-model compatibility probes remain required. The candidate
lock is synchronized once before preparation. Duplicate module installs within
that attempt can reuse evidence only while their complete installed metadata,
source content and explicit policy match; graph changes invalidate that reuse.
A new attempt always starts with fresh dependency resolution. Existing explicit
local/registry overrides are not replaced by a remembered Git lock.

uv may represent a checked moving ref as `rev=<full checked commit>#<same commit>`.
That spelling is equivalent only when repository, subdirectory and exact commit
also match; abbreviated commits, other refs and branch movement still fail.
The checked ref policy is carried separately into qualification and bound again
to the installed source identity. Frozen installs retain exact commits while the
next update check continues following the configured branch.

After the uv-managed launcher supports generation activation, an already tested
application environment becomes the live launch target through an atomic private
pointer. This avoids installing its exact packages a second time. Older
launchers make one normal uv replacement first. A manual uv reinstall/upgrade
changes the bootstrap identity and takes precedence; source checkouts and
unrelated development venvs are never redirected. Package graph and restarted
HTTP readiness are still separately verified before work resumes.
For wheel candidates, the actual bootstrap interpreter must prove it can read
that qualification before promotion. An older reader uses the same verified
wheel through the existing replacement path; an invalid candidate is an error,
not a compatibility fallback. Force restart remains unavailable when that
immutable generation cannot be promoted.
The qualified app starts with an isolated Python import path so a checkout in the
launch directory cannot replace its tested package.

After successful component activation, idle background retirement considers only proven,
application-owned ecosystem generations. Current, pending,
process-referenced and configuration-referenced generations stay. Modified
sources, unverifiable receipts, inaccessible process inventories and unknown
references are retained. Shared worker environments are kept while another
retained generation references them. The shared source store, global uv cache,
CLI installation, history and unverified legacy folders are not swept.

The last check reports its elapsed time and reused lookups. These are local
operation measurements, not a promised network or installation duration.
Storage reuse does not bypass package qualification, configured bundle/module
compatibility, source integrity or restarted-host readiness.

### Compatibility and validation boundary

The implementation was checked against the component catalog in
`microsoft/amplifier` at `33b75749920472257d1d85d20a5699ecf9d1ece7`, Foundation at
`89575c3482e3e8afe5a03df72e723cf815fa1f6c`, Skills at
`402ee0d1e75f2d13e8b090d2b10c716cd60f526d` and Unified at
`2d6962d712348ff1b92d9e24861bac3a11c131b7` before these changes.

| Implementation | Boundary |
| --- | --- |
| Foundation Git resolve/status/update | Shared storage is opt-in; exact source roots and `ResolvedSource` are retained. |
| Foundation file/HTTP/archive/custom handlers | Handler selection and existing cache behavior are unchanged. |
| Foundation Python module activation | Shared objects build into wheels from locked writable views; ordinary local/editable sources remain local/editable. |
| Skills remote sources | Compatible shared API is optional; absent API and unadopted legacy copies retain their existing behavior. |
| Unified host, worker, bundle and registered-source checks | One availability scope; separate installation and generation receipts remain authoritative. |
| Smart Tool and global uv installations | Their package environments stay separate; source sharing does not combine executables, ABI contracts or credentials. |
| Other CLI/agent/community consumers | No automatic opt-in or external cache migration; consumers can choose an explicit shared root. |

Local validation includes real offline Git repositories, uv wheel installation,
worker freeze/reuse, app interpreter delegation, protected storage and desktop/mobile
source-list rendering. A synthetic check fixture with 50 repositories, three refs
and two consumer roles required 50 Git transport requests for 300 logical lookups,
zero for the warm automatic pass, and 50 again for a manual fresh pass. This measures
request elimination, not real network latency. Installed-service, account-backed
and physical-device acceptance remain separate from these tests.

### Shared user resources and independent host downloads

Unified reads shared Amplifier settings, credentials, native conversation
history, routing, instructions, and user/workspace-authored bundles and skills.
It constructs bundle registrations from those settings rather than importing
CLI registrations. It never copies the CLI cache or registry on first startup.
A previously imported registry in Unified's own directory is ignored for
session source selection; its saved contents are retained. CLI behavior and
its default cache locations are unchanged.

Root and nested-agent Skills downloads use the current Unified generation's
`cache/skills` directory, including remote sources added during a session.
The explicitly enabled shared-model runtime adapter also prepares modules in
the app-owned cache. Local skills stay shared, and explicit user cache paths
remain authoritative. Skills' generic `cache_dir` option avoids changing
`AMPLIFIER_HOME`, which remains the shared settings/history root. Older Skills
modules must receive the component update before they honor that option;
source tests do not establish adoption by already running workers.


### App-managed Core registry updates

Included-component checks also compare app-managed Core with the latest stable
PyPI release. Eligibility requires the app's open-ended registry dependency and
wheel-only policy, an exact PyPI lock entry, and matching installed provenance.
Explicit fixed versions, constraints, alternate indexes, Git/local sources, or
unexplained changes to the recorded installation remain protected.

A local no-index wheel directory can transport the same official Core version
when its wheel filename and bytes match an original PyPI URL and SHA-256 from
the previously recorded, verified registry generation. The candidate's local
lock cannot declare that authority itself. Preparation carries the original
artifact identities in its registry receipt, checks the actual local wheel
before installation, and checks it again with the installed package before
freezing the new generation. The recorded origin remains PyPI. A different
wheel, local/editable or Git installation, wheel outside the resolved directory,
or newer local version
without its own official artifact authority remains refused. This does not
change configured source policies or enable source builds.
Directory aliases are allowed; canonical containment and the official artifact
bytes determine identity, not the directory's spelling.

Preparation pins the checked Core version in an isolated candidate and verifies
both the resolved registry version and the post-preparation installed package.
Other update tiers retain the current Core version. Frozen generation receipts
remain exact for retained work and revalidation; they do not become standing version
pins for future update checks. The Core source-build prohibition remains enabled.

### Work continues while an application update is pending

Checking and preparing an application update leave conversations usable. The
ordinary automatic policy waits for idle work. Component generations already let
running workers finish on their original version while new starts use the current
one; an application replacement still needs a brief process handoff.

### Update safely and resume

**Update safely and resume** requests one exact prepared application replacement.
The updater asks each supported active agent instance to Pause. No saved task,
objective, model hint or generated continuation message is required. The instance
owns its between-step checkpoint, children, original input, runtime and budget.
A pending provider/tool effect must settle or have its own acknowledged native
continuation; elapsed time never makes it replayable.

Steering and ordinary conversation controls stay available while Pause is pending
and while the agent retains its checkpoint. Cancel ends that execution and wins
over planned Resume. Unsupported agents finish naturally; the updater does not
kill them or claim they paused. Saved settings remain saved for their normal
adoption boundary rather than invalidating the execution's original runtime.

Once an instance confirms its checkpoint, the updater asks it to release its
process and waits for confirmation of native-writer teardown. Only the actual
replacement window holds new admission. Never-dispatched messages retain their
input IDs and their current Cancel/Stop boundary. Already accepted or uncertain
inputs are never replayed.

After the exact replacement reports healthy startup, the updater calls the
instance's planned Resume once for the original pause epoch. The instance validates
and consumes its own plan, remounts its retained runtime and continues the same
execution. A positively pre-effect withdrawal on the original host can use that
same Resume. A lost reply remains inspectable and never authorizes another call.
Neither path scans for arbitrary paused conversations at startup.

Resume does not wait for a second dependency refresh or a same-release rebuild.
The chosen candidate was qualified before handoff; ordinary subsequent component
updates continue independently. The resumed execution keeps the runtime it needs
until completion, and existing retention protects that runtime. A cache miss does
not change the execution's meaning.

The public `task.waitForUpdate` action keeps its exact task/target/command admission
contract and read-only `task.receipt`. New calls translate to the same agent-owned
Pause. Its historical goal-yield receipts remain evidence, not authority to
manufacture another input or to reinterpret an old checkpoint as a native pause.
An old wait ends when its original hook confirms withdrawal or the existing
native ownership boundary proves that writer absent. Neither case recreates a
turn. Unknown effects remain with their original owner.

An explicitly requested Install may retry a proven pre-effect lifecycle refusal
against the same prepared target. It does not clear Cancel/Stop, repeat uncertain
replacement effects or create a continuation. **Interrupt work and restart**
remains a separate, explicitly confirmed choice.

The shared meaning of Cancel/Pause/Resume belongs to
[Constellation work continuity](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/work-continuity.md).
The Amplifier adapter implements that meaning; the updater is a caller.
