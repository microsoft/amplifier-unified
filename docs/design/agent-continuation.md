# Agent-owned continuation with a thin maintenance caller

Status: direction accepted December 1, 2026; the native implementation and its
qualification limits are described below.
The observable promises live in [AP4](../../contracts/agent-protocol.v1.md) and
[CX3](../../contracts/client-experience.v1.md). This note is the implementation
design, not another lifecycle authority. The December 1 consumer UX revision
keeps pause/resume internal to maintenance; the earlier manual controls are retired.

## The outcome

A person can cancel a turn. Safe updates and planned shutdowns pause supported
work and let its agent continue after restart. The agent carries its own work
forward. The updater and experience need neither
its private goal/task schema nor a second model conversation to make that happen.
The consumer chat has no manual Pause/Resume controls; an already paused response
can still be cancelled, without silently resuming an earlier manual pause.
Frequently used operations get convenient single actions; agents can still use
their constituent supported operations and choose other legitimate strategies.

Cancel ends the current turn and leaves no automatic follow-up. Pause checkpoints
between execution steps; Resume continues that execution. Cache expiration is
acceptable. Neither operation undoes completed external effects or promises
exactly-once effects from tools that do not support them. An unresolved effect
stays with the agent/tool owner without freezing unrelated authorized work.

## Use the owners already present

The selected streaming loop already exposes `execution.suspension` checkpoints
and `ExecutionSuspended`, with native resume admission. Use those frames rather
than capture a Python stack, summarize a turn into a new input or build another
checkpoint engine. The instance adapter connects that capability to controls;
its private durable state binds the original execution and resume decision.
The live loop and delegated executions must handle suspension as continuation,
not failure or completion. A long `live_job.wait` can yield its pending-job
identity so maintenance need not wait for the job to finish. Actual active tool
effects still need their own settlement or supported detachment.

Pause state is independent of whether the connection is open or a model claims
to have yielded. Cancellation wins over a pending automatic resume. Preserve
current single-writer and input identity rules at their existing owners. Retain
the original runtime binding or qualify transfer before rehydrating a frame
under changed component code; a matching configuration hash alone is insufficient.

The updater prepares one candidate, requests pause only from affected instances,
replaces its process when those owners release it, verifies that candidate and
allows each instance to resume. Existing immutable component generations already
permit useful overlap without a new rolling-upgrade system. A running turn can
finish on its old generation; new turns adopt the current one at the existing
boundary. Shared-process replacement uses the short pause path.

## Replace rather than layer

Implement the native root checkpoint/resume path first and prove restart with
the same input and no replay. Extend it through the live loop, waiting jobs and
real delegated children before switching maintenance to it. Unsupported agents
retain a clear limitation; documentation or a renamed control cannot establish
capability.

Switch the updater to the existing instance controls, removing update-only
`handoff_maintenance.py`, root/child `saveAndYield` prompts/callbacks, synthetic
continuation from `update_drain.enqueue_goal`, and private task/goal/revision
enrollment as their replacements land. Remove the updater's continuation policy
and post-restart `requiredHost`/`requiredSources`/`componentsReady`/
`componentRestart` freshness chase. Keep original identity/cancellation checks in
normal input admission instead of duplicating update-only replay gates. Shared
settings/worktree handoff has other consumers; remove only its maintenance use.

Each slice should reduce competing decisions and failure paths, with focused
checks for checkpoint boundaries, real waits/children, crash/restart, steering,
Cancel winning over Resume, changed runtime and uncertain tool effects. Do not
make all agents use one planner, work ledger, memory layout or checkpoint format.

## Constellation and ACP

Continuation belongs behind the Agent Instance boundary; the Conversation owns
the exchange, the Experience presents controls, and Connections carry them.
These are roles, not five required services. Unified-specific agent behavior can
travel with that agent without becoming a requirement for other designs.

[ACP v1 cancellation](https://agentclientprotocol.com/protocol/v1/prompt-turn#cancellation)
ends a turn. [Session restoration](https://agentclientprotocol.com/protocol/v1/session-setup)
does not guarantee suspended execution. Use existing instance controls or an
[advertised extension](https://agentclientprotocol.com/protocol/v1/extensibility)
for optional durable pause. Keep the shared clarification small; no mandatory
new wire method, store or coordinator is proposed.

## Unified native adapter

The adapter stores the exact native frame and live-loop envelope in the existing
private `sessions/<native-id>/control-state.json` owner. The field binds one native
session, pause epoch, Stop revision and qualified runtime. It is not a prompt or
portable conversation data. Fork/export omits it; deletion refuses retained
execution until ordinary Cancel has settled it. Opaque tool arguments remain
unchanged in this private record.

Checkpoint acknowledgement follows the ordinary native transcript save and an
exact history fingerprint comparison. A suspended mount preserves that transcript
and its paused job records; normal interrupted-job recovery does not run over a
continuation. The root acknowledges pause only after owned children confirm their
teardown. Root and child native writers remain the existing Foundation owners.

Published Core 2.0.2 stays unchanged. The child adapter captures an acknowledged
native pause inside the mounted orchestrator, lets the ordinary Core execution
call return, then consumes that private outcome before publishing completion.
It does not encode a checkpoint in an error message or reinterpret ordinary
failures. The saved frame remains with the exact child owner.

Each pause record names only its direct children. Registration anchors the
ancestor chain before a descendant saves its frame, so Cancel can settle a
partially checkpointed tree without searching unrelated conversations. The same
record and native writers own this relationship; there is no separate index.

Resume consumes the saved frame before native dispatch. Losing that acknowledgement
leaves a claimed, unconfirmed execution, never permission to dispatch it again.
The same live owner may accept a new pause epoch only after confirmed resume of
the exact generation or between-turn envelope. That confirmation is not reconstructed from a claimed file;
repeating the old Pause command remains inert.
Runtime release waits for the original process and its owned cleanup; a display
label or PID lease cannot substitute for release proof. Processless continuations
retain their exact component generation independently of live process leases.
Cancel invalidates the root and settles retained descendants under their original
writers, including when an earlier hot Stop already invalidated the root. A changed
Stop, writer, history or runtime binding refuses further continuation.

Ordinary host shutdown releases an already confirmed Pause through the same
native owner; it does not reinterpret it as Cancel. Missing terminal release
proof stays non-resumable, and explicit Cancel still wins during shutdown.

The maintenance caller records only its named epoch and resume disposition. A
plain host start does not resume a saved execution. The caller must explicitly
request planned resume after proving the exact healthy replacement or its own
pre-effect withdrawal. An ordinary manual pause has no such automatic plan.

Native pause support does not mean there is work to pause. Between generations,
the live loop can hold its actual remaining delegated jobs or accepted queued
input. Its envelope has no parent frame or generation: the parent completed
normally, and only each original child's own continuation resumes. The existing
private owner saves canonical history and claims that exact envelope once. A
later child report or queued input starts an ordinary new turn, never a replay
of the completed parent's input. Persistent host children remain unsupported by
this path; they must settle through their own owner.
The same child checkpoint retains its original app-access assignment: generation,
inputs and their client context, cancellation/configuration revisions and task
binding. A cold mount restores that assignment before claiming the child frame;
it does not borrow a later parent turn or infer authority from transcript history.
The current writer, activation and child run still govern every request. An older
checkpoint without that assignment cannot resume app access, and refusal leaves
the child frame unconsumed. A cancelled child is never reconstructed or replayed.
The same confirmed pause updates its owned worker projections whether the parent
turn is active or completed. Restart reconciles older running projections only
for the same owner and exact jobs or children in the saved pause. This changes no
native outcome and never substitutes for the runtime's release proof.

Worker readiness waits for the native loop's existing ready event, after it has
restored the saved execution. An execution that ends during startup fails that
startup instead of admitting an early Resume. No delay or retry decides readiness.
If an earlier maintenance Resume failed before claiming the saved work, the
existing `conversation.resume` action can continue that exact between-turn pause.
It checks the original epoch, Cancel revision, owner and retained work, and uses
the normal native claim. It neither replays the completed parent input nor changes
the earlier updater receipt. Normal execution events own the current display;
later progress cannot reverse a confirmed Resume for the same execution. The
earlier failure remains diagnostic. This adds no consumer Pause/Resume control.

History validation grows with the admitted parent's transcript bytes. Native
capture hashes it once, and resume validates immediately before and after its
asynchronous host claim. An inert restored mount does not repeat that scan. The
host separately acknowledges the canonical paused-history save once; attribution
refreshes retain that boundary. Native file stamps alone cannot replace the
resume checks because context can change in memory. No new cache or history store
is introduced. Focused tests count those full-history passes and retain changed
history, writer and Cancel refusal checks.

If a pause
reply was lost but no pause record exists, the current native writer's existing
idle check, or the existing stopped-writer ownership boundary, can prove that
nothing remains to hand off. This ends the wait without inventing a completed
pause or calling Resume; the earlier unknown outcome remains in diagnostics.
A new host rechecks this proof before ending an obsolete wait. A newer manually
installed app also retires its matching older ordinary staged candidate, keeping
the original candidate and diagnostics. Saved requests and checkpoints remain
unresolved until their native owner settles them. A claimed checkpoint is spent:
it can never replay, but cannot veto a fresh turn after the new native writer
loads ordinary conversation history. Old runtime and cancellation bindings apply
to continuation, not that new turn. The live writer still fences its own claim
whose acknowledgement failed; a new writer does not inherit that authority.
No historical outcome is rewritten. Before replacing a spent record for a new
pause, or reporting cold quiescence, the owner checks its recorded descendants
under their native writers. Pending descendants keep their original cancellation
chain; unrelated new input remains available. No history scanner or repair store
is involved.

Current attention asks whether an earlier attempt still affects today's work.
After an ordinary check confirms the running app, a failed preparation for a
different app revision is history: `candidate-*` and the pre-replacement
validation phases never changed the serving installation. They need no surviving
drain or fabricated restart receipt. A generic background failure alone does not
prove what changed; any current replacement or continuation retains its own
ownership fence. No earlier attempt becomes successful or loses its diagnostics.
Current targets, interrupted or uncertain replacement outcomes, and component
problems keep their existing precedence. Normal host shutdown ends the update
loop; its typed closed-admission refusal is not a new update failure.

Saved command and computation outcomes are history, not present activity. The
existing [operation owner](../OPERATIONS.md#truthful-completion-and-limitations)
does not restore historical unknown outcomes into app or component update
blockers. Current observations protect live work; original native identities are
only hints for checking actual ownership. App replacement retains that native
writer exclusion through activation. A current owner or uncertain current
observation can still delay replacement, without requiring an old command's
missing final event. The original operation remains unknown in its log and
history, with no replay, invented completion or acknowledgment task for the person.

The adapter binds either an immutable qualified component generation or the exact
installed package. Package identity comes from the existing application-generation
or installer qualification and verified manifest; a pause never follows a newer
channel selection. Its existing private control-state record retains that package
even after its process exits. Application cleanup and stable-slot replacement
honor the same reference. The new host may run from its qualified generation while
the old package remains at its original address until the continuation ends.
Multiple resumes reuse the runtime manager's existing immutable-package verification;
each still checks the original qualification and manifest witness, while normal
source admission verifies the selected modules. Resume does not rehash the entire
installation once per conversation.
No package relocation, duplicate generation or new lifetime store is needed.
Mutable first-start environments remain unsupported for cross-process native
pause and finish naturally with steering available; this never authorizes a kill,
prompt replay or an invented runtime transfer.
The optional native-provider transport also remains unsupported; it cannot
claim this capability from the ordinary streaming path's qualification.

Focused checks exercise real Core/native loops with synthetic model replies and a
counted tool, original process exit and a new process, same input/generation,
steering, native writer conflicts, descendant cancellation, exact history, runtime
receipt changes, and actual AppService startup and dormant admission. The maintained
`smoke_runtime_controls.py --pause-resume` route also exercises real provider
responses and a real delegated child across process exit and cold Resume in an
owned isolated environment. It preserves the original input, call and child
identities, steering and one counted effect. Its synthetic runtime receipts
qualify the native/provider path; they do not qualify an installed generation.
Published-package smoke and live installed adoption remain separate evidence.

The between-turn adapter checks also drive the ordinary safe-update caller
through an actual worker process and public update action: the host projects the
finite jobs and children under their existing root, offers its supported pause,
confirms release, and explicitly resumes after the fixture's replacement health
proof. Persistent children remain excluded because their native continuation is
not supported. This qualifies continuity, not an installed application update.
Status, pause and planned-resume failures retain bounded internal cause facts in
ordinary logs; no exception prose or persistent consumer warning is introduced.

## Repairing an older host's saved pause projection

An older host can retain a valid, released native pause while its worker display
rows still say running. `doctor --repair-paused SESSION_ID` reconciles that one
conversation through the normal suspension and projection owners. Stop the
consumer installation through its normal service owner first. The command
requires the existing exclusive repair lock and every recorded native writer;
it leaves the service stopped and changes no continuation, input, configuration,
runtime binding or pending update. An unchanged projection is a no-op.

Use a qualified newer application package when the installed version predates
this repair. Unlike ordinary `doctor`, this explicit option runs before
active-generation delegation. Unpack the public wheel, after verifying its
published checksum and release source, into an owned temporary code directory.
The installation's existing Python can run it without installing or selecting it:

```sh
"$installed_python" -B -I -m zipfile -e "$verified_public_wheel" "$repair_code"
"$installed_python" -B -I -c 'import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module("amplifier_web.cli",run_name="__main__")' \
  "$repair_code" --data-dir "$installation_home" doctor --repair-paused "$session_id" --json
```

First run that invocation with `--help` to verify the selected command without
mutating the installation. After repair succeeds, start the same installation
normally. Its original updater still owns target confirmation and continuation;
this command neither advances the target nor authorizes a resume. Remove the
temporary code and wheel when recovery no longer needs them.
