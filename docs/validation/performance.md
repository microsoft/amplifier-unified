# Performance validation

This guide applies [WS1/3/5](../../contracts/working-set.v1.md) and
[CS3/4/7](../../contracts/client-state.v1.md) to changes in the current application
and its dependencies. It governs evidence and regression checks, without changing
public read/action contracts or claiming the target architecture is implemented.

## Declare the operation and its scaling inputs

Before changing a frequent read, publication, save or preparation path, name its
canonical owner, trigger and consumers. State what grows: active owners versus
stored sessions, messages and their bytes, retained jobs/receipts, subscribers,
requested pages or pending work. Include content shape where it matters: many
small rows, a few large tool bodies and nested mutable values exercise different
costs. Multiple growing inputs can multiply work, such as scanning every message
for every retained job.

State the intended work bound and any necessary exception. Recovery may need to
validate complete history; that is different from doing the same scan on each
unrelated update. A required linear pass over the admitted owner's transcript is
legitimate. Guard against repeated full scans per job where one transcript pass
plus per-job checks preserves the same recovery result. Trace reads, copies,
serialization, hashing and comparisons before filtering the final result. A small
response, unchanged file or quiet UI does not prove that its construction was cheap.

Slow `state.serialize` timings include their full/explicit scope and the number
of already admitted owners. Fixed scalar counts describe resident messages,
execution nodes, retired receipts and workers at entry, with separate resident,
cold and unavailable owner coverage for each count. An absent or custom container
is unavailable, not an empty history. These facts use raw built-in container
lengths without loading cold fields or inspecting bodies. They share the existing
60-entry slow-operation limit and do not identify callers, effects or historical
completeness. Timings remain inclusive; saves can also occur inside publication.

Resource collection needs an initial live-root mark and a fresh read at pruning.
Reuse that final capture while retaining its uninterrupted owner lock; scanning
the same mutable graph again before any yield adds cost without new evidence.
Keep durable-root and source-index checks inside the writer transaction, and
recapture live roots after any intervening yield. The live-root and cleanup
regressions pair traversal counts with retained-resource readback, concurrent
changes and cancellation; this is not permission to cache mutable roots across
collection passes.

When a compatible file and immutable resource store the same presentation value,
reuse one canonical encoding. Keep resource identity and transaction/rollback
ownership unchanged. Qualify changed and unchanged saves, exact readback and
borrowed nested edits; skipping writes alone must not conceal duplicate encoding.

Keep prepared file content in its final UTF-8 representation through hashing and
publication. A sparse emoji or non-Latin label must not multiply the allocation
for an otherwise ASCII history. Pair allocation checks with exact canonical
readback, mutable nested edits, inline-resource reads and atomic-write failure
handling. The publication fixture's `manager` size covers this mixed-script
shape across interleaved large owners; its timings are measurements, not a new
universal release gate.

A synchronous checkpoint can borrow its caller-owned transcript while the writer
validates and encodes it without mutation. Do not deep-copy the entire history
solely to produce immediately consumed checkpoint anchors. Recovery should copy
only the rows it changes. Keep ownership through the call, and verify that later
in-place nested edits are persisted and the earlier disk checkpoint stays intact.
Borrowed return values are not detached snapshots or reusable cache entries.

Context preservation hashes the same canonical JSON array one row at a time,
keeping temporary encodings proportional to a row rather than the full history.
The complete source is still inspected on every call. Evidence references retain
their exact size threshold and fresh post-checkpoint content hashes; values
computed before a checkpoint await cannot attest to mutable rows afterward.
Keep persistence, restoration, cancellation and failed-save behavior unchanged.
Compare this encoding cost separately from native writes and model latency.

Startup and automatic root checkpoint hooks discard their transcript result. A
context may offer `context.history.visit` to lend its current rows to the existing
synchronous writer and anchor calculation. That borrow ends before notification
awaits; only owned scalar anchors escape. Ordinary `live.checkpoint` callers keep
the detached full-history result, and contexts without the optional visitor use
their existing detached getter. Keep writer checks, continuity persistence,
nested-edit detection and failed/cancelled anchor retries on both paths. Reject an
asynchronous visitor without falling back after it may already have saved.

Prepare copied Git index stat data only in new, unpublished source copies after their
tracked-file modes and identities are final. Restore the copied metadata permissions
before leaving the existing copy owner; linked/redirected Git layouts retain their
ordinary admission checks. Keep worker verification read-only at both boundaries,
including exact source-byte hashing and refusal of intervening mutations. Compare
actual copy/publication paths and preserve source HEAD, staged blobs/modes, failure
and cancellation cleanup; a manual index refresh is not production qualification.

Application retention inspects every authoritative source once per maintenance
pass, outside runtime admission. The shared reference
reader bounds each body to 128 MiB, consumes one body at a time and retains only
its file witnesses and matched paths. A cumulative saved-history byte cap must
not prevent an otherwise valid update. Complete discovery, final witness
revalidation and the existing subprocess deadline remain; total work still grows
with the source corpus. The application caller owns its path matching, so that
pass does not also search every body for unrelated runtime-project paths.
`test_application_retention.py` grows the corpus beyond the per-file limit while
measuring read counts and temporary allocation, and covers an oversized or growing
file, intervening edits and redirects. This is not a constant-time or live-host
latency claim.

Ordinary POSIX updates leave the qualified application at its selected generation.
Removing routine stable-copy settlement also removes its payload copy, saved-work
snapshot and conditional snapshot repeat, and second managed restart. Retention
still performs its independent reference checks before deleting unused software;
explicit installer repair and the Windows launcher transaction retain their own
replacement admission. This is removal of work, not a measured live-host speedup.

Fresh installed-graph verification reads each physical checkout once with at most
two readers per call, preserves failure ordering, and settles all started reads
before synchronous return or raise; this adds no async Stop guarantee or live
latency claim.

Complete consumer-payload verification similarly has at most two synchronous
member reads outstanding. It preserves each regular-file, link, size, byte-hash
and mode check, reports failures in traversal order, and joins both readers before
returning or raising. No manifest-sized future queue, validation cache or detached
thread outlives this owner. The full validation after package probes remains: a
probe that changes the payload must not produce a qualification receipt.

An installed POSIX `--consumer-setup-observe` checks the private installation
record, launcher, bootstrap identity, manifest digest/schema and source descriptor,
plus interpreter presence/executability, without walking or hashing the complete
payload. It reuses the worker's manifest/source binding reader, not a cache across
requests. Service identity, authenticated health and active-generation rechecks
remain. Commands that start or modify software still validate every payload byte;
the status result is not complete executable-integrity evidence. Focused tests
cover running/stopped results, fresh manifest/source checks, wrong release
identities, missing interpreters and changes during admission.

An installed Windows `--consumer-setup-observe` (`windows_consumer_payload.main`
and `observe_installed`), exact `service status`, exact `service stop`, and
exact metadata CLI invocations (`--version`, `-h`/`--help`, `<subcommand>
-h|--help`, `config <subcommand> -h|--help` without `--workspace`) skip full
payload file hashing for the baseline payload (`runtime(..., verify_files=False)`):
they verify the private installation record, launcher SHA-256, owned
directories, qualification bindings (`record(home)`), manifest
digest/schema/source/version/target, `runtime/sources.json` digest/bindings,
and interpreter regular-file presence without hashing every payload member or
running the 30-second graph probe, and run directly from the stable command
without delegating execution to an unhashed generation. The Start-menu
maintenance operations (`windows_consumer --status`, `--stop`, `--uninstall`)
use the same `verify_files=False` baseline check through `installation()` and
`environment()` (verifying the private installation record, launcher SHA-256,
owned directories, manifest digest/schema/source/version/target,
`runtime/sources.json` digest/bindings, and interpreter regular-file presence,
without reading the packaged CLI's `record(home)` qualification binding).
(`observe_installed`, `service status`, and `--version` also validate any
active generation via `selected_runtime(..., verify_files=False)` or legacy
`bootstrap_identity` plus regular `Scripts/pythonw.exe`; `--help` prints the
stable baseline parser rather than delegating to a newer active generation,
while `service stop` still stops the owned task if an active generation is
damaged.) Baseline host startup in `windows_service._serve_host` calls
`apply_environment(..., verify_files=False)` before `prepare_environment()` so
`running_runtime(spec.data_dir)` performs one authoritative full
post-preparation verification scan before importing `cli` and calling
`cli._serve()` instead of two full scans back-to-back, while active-generation
startup retains launch verification plus fresh post-preparation observation.
Explicit service-start (`--consumer-setup-service`), `runtime status`, launch
(`windows_consumer._start`), `service start|restart|install|uninstall`, and
setup/upgrade paths (including `--workspace`) retain complete payload and graph
verification; these fast paths are not complete executable-integrity evidence
and have not yet been timed on native Windows.

Read-only measurements on a Mac's installed 29,622-file baseline took 23.654 s
for the first full read and 10.164 s warm, versus 0.139–0.156 s for three
manifest/source reads. Manifest parsing still grows with its inventory metadata.
These are baseline-loader timings from the candidate source, not native menu
latency or qualification of a newly installed launcher. The stable bootstrap
must receive the code through supported installer maintenance before it benefits.

Complete Windows container packaging verifies its sealed host ZIP directly,
using the same archive identity, member inventory and per-member byte checks as
staging. It no longer writes and deletes a second unpacked host solely to verify
that unchanged archive. Verification keeps one bounded member buffer and no
extraction directory; work still grows with compressed and expanded bytes. This
also removes the producer's temporary-directory prefix from Windows path limits.
The actual install and repair still validate their staged payloads separately.

Hosted release delivery carries the sealer's completed extraction validation
directly to the publisher in the same invocation. The publisher still hashes the
complete ZIP and checks its manifest, target, source and version; it need not
decompress and hash every member again. Serialized receipts carry no such reuse:
an independent publisher performs full member validation. Mutation, substituted
receipts and immutable public-name conflicts still refuse, and token-free public
native smoke remains independent. This removes one expanded-member pass per
target; measured workflow time also includes composition, compression, network,
runner queues and native smoke.

New sealed host ZIPs use explicit per-member deflate level 1. Setting only the
ZipFile level does not affect this streamed ZipInfo path. A bounded comparison
of 485 public CPython files (31.8 MB, Linux ARM, CPython 3.13.12/zlib 1.3.1) measured
66% less compression time and a 9.5% larger ZIP than level 6; decompressed
bytes/modes and repeated same-level archive hashes matched. Whole-release and
Windows timings remain to be measured on the normal delivery path. Reuse already
published archives unchanged; a different compression does not authorize replacing
immutable assets or their original receipts.

Fresh release planning likewise retains already verified recipe metadata only
for that invocation's channel selections, keyed by target, URL, digest and size.
It reads each selected recipe once instead of twice when that recipe also
establishes the published sequence ceiling. Complete release inventory and old
unpromoted sequence checks, manifest reads, frozen-plan readback and channel race
checks remain. The six-target regression reduces recipe requests from twelve to
six and total selected-metadata/readback requests from nineteen to thirteen;
this is a request-count bound, not a production wall-clock measurement.

Consumer generation launch uses the interpreter from its existing graph
verification, reducing complete inventories from three to two: one before the
graph probe and one afterward. Focused cases count those reads and still refuse
same-size byte changes and added files after the probe, while retaining legacy
launch, arguments and environment. The delegate runs from the installed stable
launcher, so normal Windows launcher refresh or a POSIX installer update must
deliver this code before that launch path benefits.

Composed application preparation now makes two complete payload inventories
instead of four: one after extraction and one after package probes. Archive
identity/member validation remains before extraction, and a changed or added
payload member after the probe still refuses qualification. The runtime archive
digest is read once instead of twice. Focused checks count the reads and preserve
malformed identity, byte mutation, mode and member refusal; these work counts do
not establish a wall-clock improvement on a person's computer.

During application activation, executable verification runs off the host loop
through the existing settled-thread owner. Cancellation waits for that read to
finish; the exact launch pointer and replacement/restart fences are rechecked
before probing. On POSIX these probes now precede the atomic selection, so a
refused candidate leaves the serving application unchanged. Windows retains its
separately qualified promotion and recovery ordering. Focused cases prove a usable
heartbeat, repeated cancellation, late failure and guarded recovery. The earlier pre-drain payload read remains
synchronous. Alienware's 0.141.38 update had a 142.899-second gap between promotion
and the replacement probe, but no per-call trace attributes it to this read.
Neither change establishes a live latency improvement or adds a cache.

Application update target discovery runs the existing serving-payload and
installation reads off the host event loop. Both still validate the full required
input and compare the serving interpreter with the installed launcher; no result
is cached or accepted on a weaker check. Work grows with payload files and bytes.
Native Alienware's update to 0.141.18 spent more than three minutes in this phase
while its health connection timed out. The focused app-update regression keeps a
host-loop heartbeat available during either slow read and still refuses a changed
launcher. This removes that blocking call site, not the scans or their elapsed
time; native latency improvement remains to be measured.

Restart confirmation likewise keeps the initial and conditional final installed
package checks off the host loop. A changed file witness can make the final read
cold, so it still validates afresh; no extra proof cache is introduced. After the
read, the same pending target and replacement fence must remain current before
acknowledgment. Focused cases keep real HTTP health usable during both reads and
reject changed targets, changed proofs, cancellation and late completion. This
does not extend the existing readiness deadline or establish that a particular
native rollback is repaired; slow validation and supervisor recovery remain
separate measured outcomes.

Stopped Windows Setup repair captures the old host's exact observed bytes once
before qualification and makes one final full inventory/hash comparison before
publishing its recovery journal. That final comparison follows the asynchronous
stopped observations; task, operation, selection, pointer, receipt and worker
witnesses are checked again afterward without yielding before journal publication.
The ordinary running refresh retains its stop and replan sequence. Exact damaged
bytes remain the rollback proof, and replacement/post-probe validation is unchanged.
`test_windows_packaged_maintenance.py` counts two complete old-host passes instead
of three and covers changes during the stopped observation and final scan, including
preservation of a completed retry journal. Native repair to 0.141.16 spanned
1,588.438 seconds from maintenance-child start to finish-child start. Its replacement
contained 30,149 files and 933,313,818 bytes; old-host scan bytes were not measured.
The change removes one old-host pass, whose work grows with files and bytes. Neither
that interval nor cumulative process I/O isolates a scan; native wall-time savings
remain unmeasured.

Final Windows payload replacement uses the installed audit's bound proof for its
component comparison inside the existing rollback transaction. Focused tests count
one installed probe, graph query and post-probe inventory, instead of two. This
removes one duplicate pass over the replacement's files and bytes; the audit still
checks the installed identity and detects probe-time payload changes. Invalid
proof or a different component graph still rolls back. Native elapsed-time savings
have not been measured.

Windows native-window reopen asks `windows_installation.prepare_background` to
check the already running task through the canonical authenticated status owner.
Preparing an unused child environment would call `windows_consumer_payload.runtime`
and verify the complete host inventory again, with work growing with payload files
and bytes. The shortcut now prepares that environment only before a command that
uses it. Focused checks count zero environment preparations and zero CLI children
for an owned running native reopen, with a fresh health read on every invocation;
first setup and stopped-start commands still prepare once, and browser fallback
prepares before its command. Task changes, failed health, cancellation and failed
payload preparation retain their refusals. Native-file validation and the usual
trust decision remain. Alienware's observed warm reopen took 95.573 seconds before
this change; that includes observation cadence and does not isolate validation.
No native elapsed-time saving is claimed until the changed path is qualified.

Consumer candidate preparation runs extraction/composition, selected-runtime
validation and the final post-probe inventory off the host loop through the
existing settled-thread owner. Each operation finishes before the next begins;
cancellation joins the current operation before the candidate can be reclaimed
and never publishes its qualification. The held-work regression makes real HTTP
health requests while each phase waits, then checks repeated cancellation,
late worker failure and safe cleanup. This changes responsiveness, not the number
of verified files or total preparation time. Activation's separate inventory and
its admission checks are outside this preparation-only result.

Startup's `update_readiness.qualify_successor` can make the first installed-app
observation when a newer published installation supersedes an older pending
restart. That cold observation verifies the complete packaged payload; its work
grows with payload files and bytes. Run it off the host loop within the existing
60-second total readiness deadline. This preserves all provenance, public-release,
dependency, isolated-probe and authenticated-listener checks. A cancelled or
expired waiter can leave that read finishing in its thread, but cannot resume
qualification or acknowledge an update afterward.

On native Windows 0.141.5, the original cold observation blocked its isolated
qualification loop for 28.071 seconds. The corrected function took 29.029 seconds
for the same observation and reached the original probe boundary in 33.711
seconds; a 50-ms heartbeat collected 476 samples with a maximum delay of 933 ms
and three delays over 100 ms. The diagnostic stopped before the probe, changed
no installed files and excluded environment setup from this measurement. This
establishes responsiveness for that read, not less verification work or complete
live recovery. An overlapping catalog-refresh timing does not identify its owner
as the blocker. `test_update_restart_successor.py` holds the cold read while real
HTTP health and catalog refresh complete, then covers success, deadline,
cancellation and a changed target, including preservation of the original failure
and refusal to confirm after the held read finishes late.

The consumer bootstrap compatibility child also includes this full inventory
before its existing 30-second graph probe. On a managed Windows installation,
20,509 files and 477,424,089 payload bytes took 223.072 seconds to validate; the
graph then took 0.562 seconds. Its former 40-second total limit could not cover
that work. The consumer child now has a finite 480-second limit: twice that
observed inventory duration plus the graph budget and startup allowance. The
legacy graph-only limit stays 40 seconds, and the ordinary process owner retains
its direct-child termination and captured-pipe settlement rules. This does not
add Windows descendant containment. This budget assumes no parallel speedup and is not a
bound for every possible payload or machine. An already installed bootstrap must
receive the correction through its supported maintenance owner; a newer candidate
alone cannot replace the old verifier.

A single read-only comparison on the same retained managed Windows candidate
measured 127.241 seconds for the two-reader inventory and 0.544 seconds for its
graph, with the same 41,019 regular-file checks and 20,509 digests. Both readers
settled. The inventory wall time was 43% lower than the earlier 223.072-second
observation, but cache and machine load were not controlled; this is neither a
guaranteed speedup nor an installed-update qualification. The diagnostic's own
Job cleanup is separate from the production command owner's behavior.

Windows supervised startup reuses a verified packaged runtime within each launch
call for its interpreter and environment. The full inventory therefore runs once
in the supervisor instead of twice, and once in the app host instead of three
times. The focused packaged-host case counts actual loader calls, checks the
resulting environment, and proves that a later launch verifies again. The stable
baseline still receives full validation, and the final inventory after package
probes is unchanged. This is a work-count reduction, not a native latency result
or a cross-process validation cache. The host publishes its native `starting`
identity before that work; the packaged preparation bound reuses the measured
480-second budget above, followed by 90 seconds for authenticated readiness after
listening. Legacy hosts retain their 90-second total. Deterministic deadline cases
cover slow preparation, expiry, late listening and phase regression; native
startup and supported launcher delivery remain separate qualification.

## Separate current presentation from historical evidence

Selecting an already admitted chat uses the existing private client commit when
its workspace needs no restoration. Unrelated hidden workspaces must not force
both conversations through history serialization. Keep actual workspace
restoration, unsaved Canvas changes and dormant admission on their existing
shared-write path; selection must also preserve pending runtime publications.

The native status adapter prepares its live scalar rows once per synchronous
poll, sharing the existing directory read frame across its observation reads.
Each leased query retains its own durable/native fences, and the next poll must
observe in-place edits even without a publication or revision bump. Compare small
and paginated catalogs, cold and warm polls, and exact public facts; this reduces
status polling cost, not the model's response time or all chat-loading work.

Direct shell-resource assembly and an uninterrupted publication to bound web
clients share that same synchronous read boundary. Prepare admitted metadata
once while preserving each client's selection, private drafts and detached
snapshot. A publication containing any full/session or non-web reader keeps its
existing path because those readers can hydrate mutable owners. End reuse before
callbacks or awaits; each new call still observes in-place edits and query fences.

The first web chat view contains at most 20 recent messages. Explicit earlier
history reads keep their existing cursor and up-to-100-message page; canonical
history and execution input are unchanged. Measure both server delivery and
browser paint with long formatted messages: a bounded 100-row response can
still construct tens of thousands of DOM elements before a chat is usable.
Pair the initial render budget with complete older-page reachability, exact saved
IDs/attachments, native display-only meaning, and unchanged authority/Stop state.
This presentation limit is not a model-context or retention policy.

Routine state carries the current fields its consumers need. Historical bodies
use existing authorized detail/history reads when they are not needed in that
view. Apply projection before expensive copying or encoding. Review every removed
field against its consumers and retain exact identity, revision and read coverage.
Do not hide a required current field or disable a control merely to meet a byte
target; omitted coverage is distinct from an empty value. If current fields remain
unbounded, report that limitation rather than claiming a total payload bound.

Derived caches and indexes retain one canonical history authority. Document their
dependency/invalidation witness, ownership, growth limit and retirement behavior.
An object identity, list length or file size alone does not prove unchanged nested
content. Count cache-validation work too. Moving a full scan to another process
changes responsiveness, but does not by itself reduce total work or memory.

Legacy/full mutable execution reuse still requires a fresh witness of the relevant borrowed builtin
content. Within that synchronous invocation, placement encoding can reuse fresh raw-node digests
while witnessing receipt and turn dependencies after projection. Bound this
temporary metadata and conservatively fall back to the complete fragment witness
near serialization limits; retain no borrowed graph between saves. Canonical JSON,
commit authority and existing memory budgets remain unchanged. Measure changed
and unchanged saves separately: this removes repeated work, not the full history
scan or the broader causes of multi-second UI latency.

For immutable completed execution records, hold current work fixed while growing
the same owner's retained messages, nodes, accounting receipts and workers. Count
actual page bytes and decoded rows for ordinary Work windows and older details,
including near leaf-split sizes, gaps after deletion, and very large individual
records. The existing row/byte bounds still apply; a page count alone does not bound
bytes. Include actual model admission, token/usage changes, new completion, Stop,
late corrections and borrowed aliases rather than qualifying only tool progress.
Report full reducer and replay reads separately from serialization and root traversal.
Pair browser switching measurements with current resident counts and complete saved
readback; moving old history off the hot tree is not evidence that every path is bounded.

Execution format checks include the actual prior application's attempted read/save
and collection against a synthetic copy: the typed root index must refuse old readers
while preserving durable root selection and artifact bytes. Same-format restart,
failed/cancelled preparation, failed commit, missing-index recovery and collection of
retained client/operation roots must preserve exact records. Qualify startup and
conversion separately from subsequent ordinary saves; an initial legacy conversion
does not establish a steady-state saving.

Exercise interleaved owners whose combined history exceeds a cache's capacity,
not only warm inputs that fit. A scan must not evict every reusable fragment
before its next use. Count re-encoding as well as retained bytes, and pair reuse
with exact readback, nested edits and owner retirement. Prefer changing admission
to increasing the memory budget when one-pass scans cause this churn.
Also switch from a warm owner that stays resident but becomes idle to a new
working set that fits the existing budget. Changing saves must eventually reuse
the new fragments; scan resistance must not protect idle entries indefinitely.

Saved output records own their immutable bodies. Their list/read/image actions
must not hydrate or copy the conversation transcript to validate output ownership.
An output write retains its location and execution revision across an asynchronous
read, then rechecks that revision, transfer authority and any explicit source
message before committing. The output tests guard against unrelated history
traversal and exercise changes during that read; do not replace these fences with
a full conversation snapshot.

A selected saved-image set shares one off-thread body/hash/PNG conversion pass
(two for chunk-manifest lookup), not a separate event-loop resume for every
image and conversion. Keep SQLite access on its owner thread and recheck the
entire set's current reader relationships after the read, including pretransport
validation. `test_output_image_preparation.py` measures these work bounds and
injects loaded-loop resume delay under the existing image deadline. Temporary
context unavailability suppresses image delivery but does not manufacture a new
input identity or silently discard the selection; a verified input change does.

## Keep a meaningful regression check

Choose a small case and a representative larger case for the affected operation.
Hold the active/viewed set fixed while growing the historical input when testing
independence from history. Exercise cold misses and warm reuse when either changes.
Use synthetic fixtures that preserve the relevant size, shape and event sequence;
an empty history or mocked-away persistence cannot qualify that cost.
Vary independent inputs separately: a fixed notice set in a growing native
catalog exposes different query work than a growing notice set without native
history. Inspect the executed query plan and work counts; selecting a few fields
or joining a small result does not prevent an earlier full materialization.

Also vary retained body bytes with the row count fixed. A constant SQL instruction
count can still hide repeated parsing of large bound JSON parameters. Scalar
queries should not bind unused bodies; measure parameter/statement bytes as well
as rows and preserve the authorized full-detail read.

Membership-only counts also have no dependency on historical read receipts.
Hold catalog membership and current notices fixed while growing that history;
root, child and archive counts should keep the same query work and bound bytes.
Current execution, preparation and loading counts likewise exclude notice bodies
and historical read receipts. Catalog discovery must not publish removals for
directories that were never admitted as chats. Exercise both notifications and
missed-notification recovery, followed by a real first transcript and deletion;
quiet repeated discovery must not hide those actual membership changes.
Attention projections must still observe current read fingerprints and reviewed
errors, including when they request only scalar fields alongside notice values.
Notice-detail and receipt consumers should not repeat owner activity aggregation
when they already join the exact current receipts themselves. Measure the full
multi-query projection with old read history, as well as its selected results.
Record the SQLite version with query-work measurements. When development and
CI or installed environments use different versions, compare the affected query
plans: flattening and automatic-index choices can turn a linear join into a
repeated scan. Keep global fact projections separate from demanded item bodies.

Prefer stable work assertions at the affected boundary: rows read or visited,
records copied/encoded, queries, publications, frames/bytes, retained cache bytes
or runtime starts. Pick the counts that expose the regression; avoid tests that
only mirror helper calls. A check should detect the old behavior and still permit
a different correct implementation. Pair the work assertion with semantic oracles:
exact history/receipt preservation, current control availability, revision and
subscriber causality, and no unintended wake, replay or provider call as applicable.
Exercise failure, cancellation, concurrent mutation or lost acknowledgement when
the optimization changes those boundaries. Select affected cases rather than
turning this list into an unrelated universal test matrix.

Declare each budget with its workload, units, scope and reason. Derive byte/count
limits from the intended resource contract and measured fixture; derive timing
tolerances from a comparable baseline and observed noise. Do not invent a universal
latency cap or loosen assertions/retries to obtain a pass. Where timing is noisy,
retain the distribution and use deterministic work counts for the regression guard.

## Record evidence that another owner can compare

Compare baseline and candidate with the same fixture, assertions, platform class
and runtime mode. Record exact source, built client, installed package and loaded
dependency identities relevant to the path; files present on disk alone do not
prove which code a process loaded. Record cache state, instrumentation, repetitions,
concurrency and provider/network use. Label source, synthetic installed and live
observations separately, and retain failed setup attempts and material limitations.

Measure the user-visible boundary as well as the changed component where relevant:
admission, acknowledgement, publication and ready/rendered completion can differ.
Do not add nested inclusive timings. Process CPU can include threads; wall time
includes waiting. Distinguish application payload bytes from compressed wire bytes,
RSS from PSS, and cold startup from warm reuse. Account for observer overhead when
it can change the conclusion. Keep diagnostic collection bounded and sensitive
receipts private. Public evidence uses synthetic data, counts and hashes rather
than transcript bodies, credentials or private environment details.

The automatic private `startup-timing.json` receipt records
`worker.runtime.verify.before_prepare` and `worker.runtime.verify.after_prepare`
only when the worker calls the existing runtime verification at those boundaries.
These fixed labels preserve caller overrides, source checks and mutation refusal;
they record no paths or configuration. A row proves that call ran; a missing row
alone cannot distinguish a skipped branch from startup failing before the call.
Each verification that invokes the selected-tool source check includes a nested
`worker.runtime.verify.tool_sources` row for that call, even if the check returns
no proof. Pair each nested row with its enclosing verification by order and
offset. Subtract its elapsed time from that verification to measure the remaining
work. Earlier receipts contain only the enclosing verification times.

`AMPLIFIER_RUNTIME_TIMING=1` is a startup-only, explicit opt-in for content-free
worker preparation and checkpoint phases in the existing bounded timing ring.
It records context view/factory, surface preparation, provider budget/refit and
checkpoint read/save boundaries. Native provider-hook start/end observations are
separate: correlate only a proven single request window with matching session,
generation and iteration; a short-circuit need not reach the end observer.
Context-view observations prefer the registered async retention/measured callbacks
actually called by the loop. With no observable capability, the existing Python
object-method fallback remains. When a capability is observed, the fallback is
left unwrapped so delegation through it does not create a duplicate view span.
Custom contexts that mix an observable capability with direct legacy calls can
still have unobserved legacy requests; absent marks alone do not prove no work.
Worker phase marks and host receipt marks separate execution from event delivery
only when their `clockDomain` and `hostClockDomain` match. Never subtract wall
clocks or add nested spans. This observes existing behavior, does not change
timeouts or enable request-body recording, and cannot explain earlier unrecorded
work. Activation and any required live worker remount remain an adoption decision.

For disposable query workers, measure delivery as well as worker calculation.
Separate executor handoffs for tiny cleanup operations can repeatedly incur a busy
event loop's scheduling delay. Keep one owned result-consumption/cleanup handoff;
the real-process transport checks bound warm-read handoffs and ensure cancellation
settles file work before releasing spool ownership. Shell query diagnostics retain
fixed failure/disposition categories and `ownerWaitMs` after transport completes.
That wait is included in `readMs`; do not add the two or interpret either as worker
CPU time. These checks do not establish a bound on unrelated host persistence work.

Shell query admission follows the data generation and requested view, independently
of the minute used for relative ages and date grouping. A clock tick neither replays
a failed read nor duplicates pending work; the existing one delayed source-change
retry and explicit Retry remain the only retries of that request. Completed results
retain their exact captured clock. While a current-clock result is pending, the
same view keeps its previous page with the pending marker; changing its filters,
scope or descriptor drops incompatible coverage. Clock-boundary regressions check
worker counts, unchanged source fences, fresh age/date results and immutable pages.

## Keep qualification proportional to risk

Follow the [fast publication policy](release-qualification.md#qualification-policy).
Run the affected regression and changed user flow; use installed built assets when
the claim depends on packaging or browser/server integration. Reuse exact applicable
receipts rather than repeating unrelated suites. Broad checks belong to the
nightly/manual owner, not a routine per-release campaign. This guide adds no blanket
merge or publication gate.

Keep budgets and measurements with their executable fixture or exact evidence
record. Update them when workload or contract changes, with a reason and retained
comparison. Link that evidence from the PR; passing one fixture is not a claim
about all histories, platforms, provider behavior or deployed user latency.

### Cold browser startup and HTTPS delivery

Measure complete critical-asset downloads over actual TLS, including time to first
byte and time to last byte under concurrent host work. A fast health response,
HTTP-only fixture or completed response headers does not prove a usable reload.
Tiny repeated executor reads can multiply a busy event loop's delay across one
asset. Keep transfer buffers bounded and honor slow-client backpressure, rather
than loading arbitrary files into a permanent cache or bypassing authentication.
`tests/test_static_files.py` checks the real HTTPS path's read count as asset size
grows, exact bytes, validators, ranges, disconnects and static-file confinement.
Run these checks when changing file delivery or upgrading its HTTP dependency;
retain aiohttp's file and routing checks when adapting its transfer path.

## Long-lived conversation baseline

`tests/fixtures/session_history_scaling.py` exercises the actual host save/publication
boundary in an isolated instance with one current turn and no provider or subscribers.
It grows completed message bytes, worker records and accounting receipts separately,
retains first/warm timings and a profile, and verifies that saves retain the history
without starting execution. Run it inside an owned DTU, with that checkout's normal
dependencies, using `python tests/fixtures/session_history_scaling.py --output DIR`.
It is a diagnostic fixture, not a passing latency gate or live-host forecast.

Include retained live placements as well as retired accounting: their turn IDs
must resolve and tool observations must use valid canonical identities. Assert
that the expected rows survive durable readback. Otherwise a fixture can silently
filter out its historical tools/model calls and measure a much cheaper save.
The observation case changes a receipt before each of its four timed saves. The
following profiled save leaves execution unchanged; label that profile separately
from the changed-receipt timings. Unchanged-history reuse is
not evidence for that path. `test_accounting_projection_copy.py` also grows plain
historical receipts while checking independent copies and bounded generic
recursive-copy work; custom and nested receipts keep their existing copy behavior.

Use the measured dominant work to choose a change. Current caches may make moderate
unchanged histories cheap while larger bodies fall back to full preparation; measure
both sides rather than increasing cache limits as the default fix. For each implemented
separation, add deterministic work assertions at its canonical boundary, alongside
exact old-detail retrieval, pending-effect preservation and failed-save/restart checks.
Hold active work fixed while growing *that same owner's* completed history. Also vary
current subscribers and concurrent owners independently when validating publication.
Passing a recent-message window test does not establish bounded saves, admission,
agent reads or model context. Measure those boundaries separately.

Native history refresh obeys the same subscriber boundary as runtime progress.
`test_history_publication_scope.py` exercises resident roots and workers with a
viewing client and an unrelated Home client: progress must neither rebuild Home
nor rescan unchanged attention. Real title/error changes still reach both clients;
dormant catalog and workspace membership changes retain their broader scope.
This avoids multiplying publication by unrelated viewers without changing history
authority or claiming that the affected owner's save is history-independent.

Agent history reads refresh catalog metadata without refreshing transcripts open
in browsers. Catalog discovery releases its lock before those display reads;
per-conversation load locks still protect transcript consistency. The maintained
automatic-history regression holds a real browser transcript reader open while
agent list/read requests finish for another chat, across both incremental and
forced refreshes. It also checks exact returned history, the selected draft and
the absence of runtime starts or sends. Growing or refreshing one conversation
must not serialize unrelated history queries behind its display work.

Text-only agent history read/search also omits execution activity reconstruction.
Its canonical transcript, native input identities, voice/peer alignment and scope
checks remain unchanged. `test_text_history_does_not_read_execution_events` rejects
execution-log reads through the actual text query, including relocated logs, and
checks that ordinary browser history still returns saved tool activity. Compare
query outputs and event-read counts while growing retained events independently
of transcript text; an output limit alone does not bound work before filtering.

Internal admission reads keep their loading fence in memory and commit the final
history or error once. They must not serialize the same retained execution merely
to announce that the read has started. Explicit client history loads keep their
loading publication. The same regression covers cancellation and a later read,
draft edits during the read, and unchanged canonical history without starting or
sending conversation work. Use the scaling fixture's `--operation history-load`
mode to compare cold admission and changed-history refresh across several owners;
check publication counts and exact durable history/execution as well as timings.

`tests/fixtures/execution_publication_scaling.py` keeps up to six large owners active
in one actual service. It distinguishes cold saves, scalar/token saves, nested
execution changes, current-placement changes with unchanged retired accounting,
and worker-report updates, checks exact durable readback and
records wall/CPU time plus the existing preparation budgets. Run it inside an
owned DTU with `python tests/fixtures/execution_publication_scaling.py --output DIR`;
`--source PATH` selects a frozen comparison checkout. A single-owner cache hit
cannot qualify concurrent-owner behavior or hide eviction churn.
Use `--reservation-bytes 512` to exceed a single accounting witness's size with
synthetic retained assignment details, and vary `--owners 1` through `--owners 6`
separately. This is a stress shape, not a measured live receipt schema. Keep the
same total preparation budgets in both runs: a larger history becoming cacheable
can still make concurrent owners slower through eviction and repeated bookkeeping.
Measure cold misses, current-placement changes and nested accounting changes;
unchanged whole-execution reuse alone would hide those costs. Retain rejected
comparisons when a proposed cache change improves one owner but regresses several.

Unchanged execution may reuse its existing committed projection only after the
original content, owner and resource evidence match; input digests and pending
flags promote with the same successful pointer commit. The content comparison
still visits the retained execution bytes. This short-term reduction in repeated
conversion is not proof of history-independent work under WS5. Keep measuring
that remaining cost; do not increase retention limits to make a benchmark pass.

For a synchronous private save, already canonical retired accounting can go
directly to the existing encoder after the complete input witness excludes custom
hooks. Check allowed fields, usage values and unique identities first; rows that
need filtering or ordered reduction keep the original detached projection.
Borrowed rows must not escape through an inline/public result or survive the save.
Nested alias edits must still change the exact durable JSON and content hash.
Prefer removing this redundant projection/decode work to retaining another graph
or increasing a cache budget. `test_execution_references.py` checks this path
against the canonical encoder and preserves public deep isolation.

When current work changes but retired accounting does not, reuse successful shape
validation from the existing committed reference only after the fresh builtin-only
input witness and owner match. Derive that digest during the existing content pass;
do not add another traversal, decoded history cache or retention budget. Changed
retired content, owner or custom values must take canonical validation again. The
same regression checks repeated current updates, nested edits, rejected fields,
duplicate identities and exact readback. Placement lookup must still use receipt
identities after canonical copying; custom copy hooks can change those identities.

The fallback retired-accounting preparation cache witnesses independent 128-row fragments
within the same 8 MiB witness and 64 MiB accounting budgets. It retains compact
JSON and witness digests, decoding detached rows for each save. Non-JSON values
keep the original projection. Encoding, accounting and committed/provisional
reference metadata share the existing 128 MiB total budget; accounting and
reference metadata each remain capped at 64 MiB. Encoding may borrow unused space
so several active histories do not cyclically evict one another merely because
one partition is full. A changed receipt
reprojects and sizes only its changed fragments; duplicate `(sessionId, id)`
identities and unsupported values keep the original whole-list reduction.
Size accounting charges retained text and metadata, not a second decoded graph.
`test_execution_preparation.py` checks changed-fragment work, cross-fragment
aliases, duplicate precedence, eviction, oversized fallback and six interleaved
histories without repeated fragment conversion/encoding;
`test_execution_references.py` retains pointer-failure/retry and resource checks.
Observed placements reuse the existing canonical JSON fragment cache after
witnessing each source fragment, its current turn membership and its exact
accounting receipts. Changed dependencies re-run the canonical projection;
unchanged fragments avoid repeating placement validation and JSON encoding.
Two pending-observation/voice facts accompany each canonical fragment under the
same content, turn and receipt witness. Saving unchanged fragments uses those
facts without decoding the encoded placements merely to derive reference flags.
This uses the existing encoding budget, not a new retained graph. Inline values
and unsupported inputs keep the original projection. The reference tests also
check changed receipts shared across fragments, removed turns, rejected rows
and small-budget fallback against complete canonical readback.
The tests also compare the pending flags and complete saved history after changed
voice lifecycle, removed turns and rejected placements, including a small-budget
fallback. This still traverses source witnesses and may decode fallback accounting
fragments; it is not history-independent publication or a fix for unrelated
storage GC delays.

For repeatable comparisons, `execution_publication_scaling.py --cycles 4` records
87 publications for three owners (three cold, 84 steady); `--size small` uses
four receipts and ten placements per owner. Run several fresh processes against
each exact source, alternate comparison order, and compare `executionSha256` and
publication counts as well as timings. `--profile` is a separate instrumented
run, not a latency sample. Process I/O counters include kernel writes beyond
application payload bytes, and peak RSS includes setup and final readback.
The `nested` event changes accounting usage (also aliased by its live placement)
and the current tool revision together. These are synchronous service publications,
not provider, browser, concurrent-dispatch or native cold-start measurements.

## Agent preparation and tool reads

Native checkpoint persistence and host notification are separate work. Save each
required transcript checkpoint, but publish its bounded collaboration anchors only
when their message/index/generation values change. A failed notification must not
be remembered as sent; a new worker must establish its own first notification.
`tests/test_host_session_resume.py` grows consecutive tool results while assistant
anchors stay fixed, checks exact saved results, changed generation/message anchors,
and notification failure/cancellation. The notification count must remain constant
for unchanged anchors rather than causing a full host save for every tool result.

`tests/test_agent_state_read_cost.py` grows retained question metadata while
holding the requested state fixed. Agent reads share the directory's existing
synchronous read frame across navigation, attention and workspace projection;
each section must not copy the same retained metadata again. An overview may
also prepare its independent frozen directory reader. This reuse ends before
yielding or returning: the next read observes current inputs, and mutation owners
still invalidate derived views. Explicit complete compatibility reads keep their
hydration path outside the frame. The directory frame checks cover exceptions,
inherited task/thread contexts, admission and durable/native changes. This bounds
duplicate preparation, not the cost of one preparation or all historical reads.

State preview budgets apply before encoding, not just to the returned payload.
Reject oversized histories and text using bounded inspection before measuring
exact JSON size; retain existing character limits, omitted-value pointers and
explicit paging. The same test file grows message history on repeated reads
after the canonical notification projection is prepared, and grows individual
text values while bounding visits and encoding work. This does not qualify the
initial notification scan as bounded. Nested edits must remain visible
on the next read without a new publication or preview cache.

`tests/test_runtime_progress_backpressure.py` grows retained worker reports from
one to 475 with a large saved task body. Bridge diagnostics must produce zero
conversation saves/publications while remaining inspectable in pending and
durable diagnostic capture. Terminal execution receipts still commit immediately.
Inspection reads a bounded indexed diagnostic tail; absent or disabled capture
does not mean an operation succeeded. Historical captures retain their normal
retention policy.

`tests/test_preparation_context.py` checks one host preparation read per request,
explicit partial coverage, isolated concurrent requests and cancellation. The
existing surface/reaction/coordination/memory owners still construct their own
sections; unavailable data retains each consumer's existing behavior. The snapshot
is retained only with its bounded request record for the one unsent refit; a new
model request obtains a fresh snapshot. It does not replace memory or Work
revalidation at send. `tests/test_pretransport_refit_native.py` exercises the
real installed loop and selected-provider path with a timed-out image read:
the refit must not collect all context again, and changed/unavailable authority,
Stop and changed inputs must still prevent transport, including under Full access.
The native surface/awareness probes check selective images, fresh per-request
observations and clean durable history through the real runtime.

`tests/test_app_control_validation.py` exercises the mounted app tool with the
loop-live execution wrapper. Only host-declared independent reads may overlap;
dispatch and context/delivery mutations keep their ordering. Loop-live's real
engine checks preserve hook denial, delayed-approval revocation, cancellation,
call identity and default serialization. No model-provided flag grants this
behavior. Compare overlapping waits with a serial baseline; do not claim remote
provider latency or end-to-end live improvement from a synthetic transport.

## Quiet background observations

Quiet-watch storage has a separate history from client navigation observations.
`tests/test_observation_store_queries.py` holds selected reads and active work fixed
against 0, 100 and 1,000 unrelated retained watches. It measures actual SQLite
instructions and decoded rows/bytes, compares exact reports and list ordering with
the original scan, and preserves expiry, lease recovery and unknown handoffs.
Session/watch/state indexes must constrain SQLite work before body decoding;
fewer decoded rows alone can hide a broad index scan. The indexes derive from the
existing canonical JSON and do not rewrite it. Their first creation reads retained
records; this is not a constant-time startup claim. Complete public lists still
grow with the requested records, and genuinely active work still requires visits.

## Provider requests and cache observations

Keep reusable instructions, tools and accepted history stable while their meaning
is unchanged. Fresh request observations belong at the existing request-preparation
boundary; do not insert changing timestamps or reorder unchanged content ahead of
the reusable prefix. Check the final serialized provider request, including retries
and continuations, rather than assuming the host's message list is what was sent.

The provider owns wire caching policy: qualify the actual endpoint, API route,
effective model and deployment. An OpenAI-compatible name or inherited adapter
does not prove support for OpenAI cache fields. Reuse existing capability/endpoint
owners; do not create a host-wide model allowlist or a parallel cache manager.
Preserve caller settings, unsupported-route behavior and request input immutability.
Exercise more than one model tier and initial/continued requests. A repeat-prompt
probe establishes functional reuse, not a general latency guarantee.

Carry reported cache usage through both normalized responses and event telemetry.
A reported zero is a miss; absent usage is unknown. Do not invent cache writes,
hits or prices. Keep these distinctions in provider tests and host aggregation.
Measure request bytes separately from input tokens and cached tokens: a high hit
rate does not remove client encoding, uploads or server-side preparation work.

Historical images and tool results remain with the canonical transcript/context
owner. Removing them or rewriting opaque native items in a transport adapter to
meet a byte target is not context management. Qualify any selective context change
across resume, compaction, authorized retrieval and pending tool pairs before
adoption. See the [provider audit](provider-cache-audit-20261031.md) for the current
source checks and remaining limitations; it is not a runtime capability registry.

## Locating input acknowledgement delays

The existing bounded host performance snapshot records six fixed input phases:

- `input.history`: the send/retry dispatch's history-loading check, including a
  cold load or a warm no-op.
- `input.configuration`: that dispatch's configuration refresh.
- `input.runtime.prepare`: next-message configuration, worker readiness and any
  pending model selection. A mounted worker may make this a warm no-op.
- `input.runtime.admit`: waiting for the worker admission lock, any intervening
  retirement/restart, authority checks and the transport write for send/retry.
- `input.runtime.ack`: waiting for the native send/retry reply after admission.
- `input.delivery.publish`: successful delivery settlement, including the host
  state-lock wait, draft settlement, persistence and publication.

These use `operations` and the existing bounded `slowOperations` ring; they do not
require `AMPLIFIER_RUNTIME_TIMING`. The only correlation metadata is the existing
bounded conversation ID. They retain no input IDs, bodies, settings or exceptions.
Each completed phase is measured on error/cancellation too; a recorded duration
is not proof of success, delivery or replay safety. The final publication phase
is reached only after a successful native reply. Deferred input, steering and
passive delivery checks do not acquire new native send/retry phases.

Durations are inclusive wall time, including event-loop scheduling. In particular,
ACK time is not native CPU time, and publication includes lock waiting. History,
configuration, preparation and admission can contain other diagnostic operations;
do not add their totals to nested history/save/serialize/publication measurements.
These phases do not cover every dispatch step, concurrent inputs are not individually
correlated, and operation totals aggregate since startup. Use recent bounded samples
alongside the HTTP timing and current session state; an absent sample can mean a
phase was not reached or fell below the slow-sample threshold. This instrumentation
locates delays; it neither fixes them nor establishes a live latency guarantee.

## Maintained client smoke

`tests/web/client-traffic-browser.mjs` uses the real server and built client
with synthetic retained task history. It grows history from one to 128 large
records while holding current fields fixed; opens Work, details and runtime
panels; observes causal-only updates and reconnect; and reads a complete historical
record through paged details. It checks frame/projection growth, application-root
rendering, view-report feedback, current controls and unchanged canonical history.
Its byte budgets are scoped to that fixture; timings are diagnostic.

Causal-only samples wait for both shell requests and the selected conversation's
current, ready work receipt. The fixture verifies one initial native-catalog
read and stops only its periodic discovery loop: no external native history is
being added. Selected transcript/work readers remain active, and material frames
are never removed from a measurement. Delayed work reads must finish before
sampling; removing the revision-only render guard must still fail the unchanged
render assertion. See the [readiness follow-up receipt](client-traffic-readiness-20261030.json).

`tests/test_attention_demand.py` holds the viewed/resident set fixed while
growing acknowledged notice owners and their resolved-question history. Routine
views read existing notice facts without decoding unrelated session summaries;
selected details and bounded navigation receipts keep their exact fingerprints.
Global counts still aggregate scalar notice/read facts, and explicit Activity
retains all notices for review and mark-all. Neither path claims constant-time
global counts or a total byte bound. The check records SQLite work and diagnostic
CPU alongside decode/visit counts, and preserves native naming, workspace,
suppression, current read receipts and transaction boundaries.
Its native-catalog case keeps 220 notice owners and two residents fixed while
growing unrelated native rows from 300 to 27,000. Selected notices, visible read
receipts and explicit Activity must preserve their exact results without growing
SQL work with that unrelated history. This covers canonical native metadata for
local notice owners without scanning native-only rows that have no notices.

`tests/test_directory_scalar_payloads.py` holds the catalog and current notice set
fixed while growing retained body bytes. Scalar notice/revision queries must keep
their SQL inputs bounded by the requested metadata; full-detail reads retain the
exact bodies. Summary-only edits still invalidate observations, and frozen readers
retain their own state. The overlay encoding checks exercise mixed scalar/full
query order and reuse each variant only until the installed overlay changes.
These checks bound SQL inputs, not all live-summary preparation or global counts.

`tests/test_observation_receipt_cost.py` varies current read receipts against a
27,000-row native catalog and changes actual public facts to invalidate warm reuse.
One scalar join matches fingerprints and canonical owner roles; resolving those
same owners again in batches must not multiply preparation. Its semantic oracle
covers root/worker/internal roles, native suppression and stale fingerprints.
`tests/test_directory_page_cost.py` checks first, middle and late ordinal pages
without assigning a window rank to every owner. The existing directory-state
checks retain global positions, negative indices, private-state filtering and
stale-revision refusal. Their SQL budgets measure query work, not constant-time
global ordering or a guaranteed live-host latency.

`tests/test_coordination_current_cost.py` grows unrelated, incoming and outgoing
command history while holding the current 32-request page fixed. Select bounded
candidate IDs through the existing sender/target indexes before fetching bodies;
the final page keeps insertion order and deduplicates requests involving both
sides. Reads stay on the caller's transaction and observe uncommitted receipt
changes and rollback. Cancellation remains a projection of the saved receipt,
not a rewritten outcome. The measured query bound does not cover initial index
creation, grants, pending proposals or other coordination operations.

The additive Extended browser registration belongs to the nightly/manual lane. The separate
`Client performance smoke` workflow selects affected PR paths and supports manual
runs; it is not a required status or a publication dependency. Run it locally in
the owned test environment with the production client built. Its synthetic runtime
does not qualify native recovery, model calls or installed-package provenance.

For nested programmatic tools, retain a large-row history work-count regression
(at least 36,000 rows, seven child completions): no full history read, native
store save or continuity export for verified inner completion, while each
control/writer check still runs. Qualify the actual Core/Live dispatcher and
ordered parent append, failed child results, context mutation, compaction and
Stop during a nested call. Untrusted or unavailable dispatch attribution takes
the full-save path. Ordinary direct-tool full-save counts must match the baseline;
do not add a second durable-append callback that doubles their persistence work.
Include actual Work-wrapped Full/incomplete-assurance children sharing the enclosing
checkpoint, and verify that their assurance eligibility remains unchanged.
This reduces nested completion work without eliminating the remaining enclosing
transcript persistence cost or adding a stronger crash-recovery guarantee.

Next-message preparation uses a private startup projection before its detached
copy, while Send retains its original complete frozen snapshot. Ordinary startup
does not copy execution or message history again; forks retain their full captured
messages. Qualify selected-field aliases, pending choices, authority, Stop and
owned preparation failures without changing direct `prepare()` return semantics.
Measure the first capture and second preparation copy separately: reducing the
second copy does not establish a native startup or history-lock latency improvement.

Automatic host-history diagnostics separate `history.merge`,
`history.activity.apply` and `history.publish`. The enclosing
`history.native.refresh` includes execution-owner acquisition, activity and
publication, so these durations overlap. Counts are phase calls, not message
counts; these clocks do not measure the worker's native history load. Loading,
busy and error paths retain the existing inclusive `history.load` timing.
