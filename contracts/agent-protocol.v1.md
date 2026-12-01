# Agent protocol — v1 (RATIFIED 2026-10-02)

Clause prefix: **AP**. Parent: [family vision](../docs/architecture/VISION.md).
Governs ACP agent adapters and the host that calls them.

## Who builds against this

Amplifier adapter/runtime maintainers, generic host implementers and independent ACP clients.

## What it is

An agent adapter wraps the native application runtime. The generic host uses ACP
for execution, rather than importing an engine's objects or storage implementation.

```text
host or independent ACP client -> ACP adapter -> native runtime and storage
conversation participation -> adapter/runtime-chosen execution binding
native execution identity -> adapter kind + native session ID + exclusive writer
optional capability -> negotiated extension or explicit unavailable result
```

[Protocol fit](../docs/architecture/protocol-fit.md) contains the mapping inventory.
The [supported pilot record](../docs/validation/acp-supported-composition.md)
separates exact-version acceptance from these promises and later source review.

ACP's session is not assumed to be the experience's shared conversation. Adapters
own that mapping and their context/memory strategy, including whether one instance
uses separate native contexts or retrieves connected conversations into a shared
working context. Standard protocol behavior remains intact; no invented ACP field
is required merely by this distinction. [HP7](host-protocol.v1.md) maps the shared
conversation boundary within Unified. External work or an event response need not
produce a chat reply; an agent's supported triggers and outcome channels belong to
its implementation.

For Constellation participation, the
[Agent Instance contract](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/agent-instance.md)
owns the continuing participant's outward promises. AP governs Unified's ACP
adapter and host boundary; the [composition mapping](../docs/architecture/VISION.md#constellation-boundaries)
identifies the other owners without requiring this adapter to implement every role.

The [optional Unified public-agent profile](../docs/architecture/unified-acp-backend.md#optional-unified-public-agent-instance-profile-candidate)
maps continuing identity, original-input inspection and existing task controls
without redefining ACP sessions or cancel. It is a candidate serving profile:
plain ACP is unchanged, source attribution grants no authority, and its scoped
evidence does not imply every Agent Instance or multi-tenant promise is qualified.

## The promises

1. **AP1 — Use one execution boundary.** New host execution reaches every agent,
   including Amplifier, through negotiated ACP. Standard capabilities precede
   extensions. Direct native access remains inside the adapter, not a production shortcut.
   Broken: an Amplifier-only host path bypasses the interop tests. Affected: replacement agents.

2. **AP2 — Preserve native composition.** The Amplifier adapter retains supported
   bundles, providers, tools, hooks, contexts and loops. Adapter extraction is not
   permission to substitute a differently constrained engine or discard capabilities.
   An explicit dependency-preparation policy must be enforced by the native owner
   before readiness and throughout its applicable execution lifetime. A readiness
   claim cannot replace enforcement or silently weaken the requested policy.
   Broken: ACP adoption silently removes a provider or live loop. Affected: Amplifier users.

3. **AP3 — Keep identity and authority.** A native execution session retains its
   agent/native identity; one execution owner writes its native history. A shared
   experience conversation can have several agent participants without merging
   their native identities or becoming owned by one of them. ACP loading/resuming and lock
   acquisition preserve that authority; UI attachment neither changes engines nor takes ownership.
   A live Amplifier worker retains its exclusive writer while busy or idle. Idle
   retention, replacement and takeover save and retire that owner before a fresh
   worker acquires it; there is no ownerless live parking or hot reacquisition.
   Broken: a new viewer starts a competing native writer. Affected: every session participant.

   Experience-owned public context may be retrieved through standard MCP supplied
   at the ACP boundary. Current room membership and the saved participant/source
   binding authorize reads without another approval gate. Transport credentials
   confer no other room, private history or host control authority. Source-owned
   paging and text continuation preserve attribution and explicit omissions;
   revocation is checked before reading and before returning an asynchronous result.
   Absent HTTPS configuration or unadvertised HTTP capability leaves ordinary
   chat unchanged. A rejected advertised attachment remains an explicit failure;
   it does not silently remove tools or create a replacement execution session.

4. **AP4 — Translate lifecycle faithfully.** Prompt completion, cancellation,
   permissions, errors, tool progress and resource callbacks retain upstream meanings.
   Capabilities without a faithful mapping are explicit limitations or negotiated extensions.
   Broken: an admission response is treated as a finished turn. Affected: clients and automation.

   **Cancel** ends a current turn with no automatic continuation; it preserves
   completed effects and waits for new instruction. **Pause** asks the execution
   owner to save continuation at an execution boundary. A confirmed pause survives
   process/system restart. **Resume** rehydrates that execution and continues from
   the boundary, even when provider caches have expired. The instance owns private
   state, children and uncertain effects; callers do not reconstruct a continuation
   from conversational prose or resend old input to simulate one. A pending pause
   does not itself revoke steering or become permission for an extra step after
   the owner reaches its checkpoint boundary. A concurrent Cancel suppresses
   automatic resumption.

   ACP v1 `session/cancel` cancels a turn; `session/load` and optional
   `session/resume` restore sessions, not a guaranteed suspended execution. Durable
   pause/resume is an optional agent capability exposed through its existing
   control boundary or an advertised extension. Neither a mandatory new service
   nor Unified's private task/goal schema is required. See the
   [continuation design](../docs/design/agent-continuation.md) for implementation
   scope; these promises do not declare current native or external-agent parity.

   Optional conditional retirement is distinct from Stop and session closure.
   A host may close an idle attachment only after its exact native owner
   acknowledges that the attached execution has saved and retired, with no
   remaining work using the connection's tools. A completed prompt, advertised
   resume support or inherited wrapper metadata is not that acknowledgement.
   Refused or uncertain retirement retains the attachment and its authority;
   timeout never authorizes killing work. New input and retirement are fenced
   against each other. Durable conversation, endpoint, workspace and native
   session identities survive; waking uses exact resume without replay.
   Automatic cleanup follows the owner's existing warm-worker retention policy,
   not every completed turn. Advisory retention requests require a fresh policy
   and native-owner check and confer no closure authority.

5. **AP5 — Keep advanced behavior optional.** Standard config options expose supported
   session controls. Composition administration and advanced runtime controls have
   separate scoped interfaces; their absence never blocks an ordinary supported turn.
   Broken: a generic ACP client must implement Amplifier's settings UI. Affected: community clients.

6. **AP6 — Report legacy compatibility honestly.** Classify existing native sessions
   as qualified for resume, temporarily owned elsewhere, read-only, or unsupported
   with a reason. Preserve their records. Never recreate state by replaying past tool work.
   Broken: failed resume becomes a silent new conversation. Affected: users with historical work.

## Not in v1

Cross-engine session conversion or identical advanced features in every peer; promote
only with explicit semantics and independent acceptance. No new kernel protocol dependency.

## How the kit checks it

The [installed Unified backend](../docs/architecture/unified-acp-backend.md)
applies AP3/AP4 to persistent host attachment: connection loss releases observation,
while the host retains admitted work. Explicit Stop and host shutdown remain
distinct operations. Multiple attachments do not acquire competing native writers.

- AP1/AP4: run our host with another ACP agent and our agent in an independent client.
- AP2/AP5: compare every affected module-class implementation and advertised control.
- AP3: race independent clients/hosts against the same native session and inspect writes.
- AP3/HP7: connect two agents to one conversation and one agent to two conversations;
  check shared transcript ownership, authorized retrieval and distinct native writers.
- AP6: exercise legacy roots, children, missing modules and interrupted ownership.

Inspect the full control inventory before declaring native feature parity.

## Open questions

Which advanced loop controls need extensions beyond current upstream capabilities?
Which extracted native policies need separate reusable packages to keep the agent boundary small?

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-11-09 | Require truthful enforcement of explicitly requested dependency-preparation policy. | [Native preparation boundary](../docs/architecture/protocol-fit.md#native-dependency-preparation); focused worker qualification remains separate from ACP parity. |
| 2026-11-07 | Scope exclusive execution ownership to native identity, separate from shared conversation participation. | [Conversation ownership design](../docs/architecture/state-and-storage.md#conversation-participation-and-execution); implementation qualification remains pending. |
| 2026-10-02 | Ratified for implementation; exclude amplifier-agent as the native backend. | User approval of the plan and direction; implementation evidence remains separate. |
| 2026-10-02 | Initial AP1–6. | [Native runtime and external adapter review](../docs/architecture/evidence.md). |
