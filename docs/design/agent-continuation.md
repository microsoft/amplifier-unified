# Agent-owned continuation with a thin maintenance caller

Status: direction accepted December 1, 2026; native integration remains pending.
The observable promises live in [AP4](../../contracts/agent-protocol.v1.md) and
[CX3](../../contracts/client-experience.v1.md). This note is the implementation
plan, not another lifecycle authority or a claim that Pause is already shipped.

## The outcome

A person can cancel a turn, or pause it and continue after an update or restart.
The agent carries its own work forward. The updater and experience need neither
its private goal/task schema nor a second model conversation to make that happen.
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

Switch the updater and bundled controls together, removing update-only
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
