# Shared client experience — v1 (RATIFIED 2026-10-02)

Clause prefix: **CX**. Parent: [shared-client vision](../docs/clients/VISION.md).
These are proposed observable behaviors, not a claim of current parity.

## Who builds against this

Web, TUI, Amplifier for Mac and future Windows client builders, the Unified host,
and acceptance reviewers. [DC](desktop-client.v1.md) specializes desktop journeys.
Platform implementations retain their own presentation contracts.

## What it is

```text
Choose host/workspace/conversation -> read and follow -> compose -> send
  -> pending delivery -> accepted -> working / needs input -> settled
Disconnect -> reconnect -> reconcile the same conversation
Ownership blocked -> Continue here -> acquiring -> acquired / still blocked
```

The state and delivery meanings come from [CS](client-state.v1.md).
The current HTTP/SSE spelling remains in [the wire contract](../docs/clients/live-sessions.md).
The target AHP/ACP boundary follows [HP](host-protocol.v1.md) and [AP](agent-protocol.v1.md).

## The promises

1. **CX1 — Orient and navigate consistently.** Every client makes its execution
   host, workspace when present, and conversation discoverable. People can start
   standalone work, find required attention, and retrieve saved conversations
   without a mandatory project choice or knowledge of agent internals. Selection, creation,
   rename and history navigation remain available; selection responds locally
   while loading/preparation continues.
   When explicit keyboard navigation replaces or disables the focused control,
   give the person a meaningful place to continue in the new view—for example,
   its heading or next relevant control—using the platform's equivalent for
   accessible navigation. Background updates and delayed results must not take
   focus or move the view away once the person has moved on.
   Broken: returning requires reconstructing context, a click leaves the old
   selection unexplained, navigation loses focus, or reading needs an
   execution lock. Affected: people finding work.

2. **CX2 — Make sending feel immediate and remain truthful.** Send clears the submitted
   draft into one provisional bubble while preserving subsequently typed input. Delivery
   states and safe retry follow CS4; editing a definitively unsent final input need not fork.
   A settled failed turn offers an explicit Retry where the ordinary input owner
   supports resubmitting it. This is a new attempt with the current selected
   settings, not a promise that earlier model/tool effects did not occur. Use the
   same history-revision and replacement confirmation as edit-and-resubmit;
   unresolved delivery is reconciled before any resend. Retain the failed attempt.
   Broken: the submitted text lingers as a draft, disappears on failure, or appears twice. Affected: people composing work.

3. **CX3 — Give controls the same meaning.** Send, queue, steer, cancel,
   answer, detach and takeover remain distinct. Clients expose only supported semantics;
   pending questions are answerable once and conflicts refresh the shared result.
   In the bundled chat client, Send now follows the conversation: active work uses
   its existing settings; an idle owner starts the next turn with the chosen settings.
   A finishing run does not require the person to choose another delivery mode.
   Saving future settings cannot block active input, and uncertain delivery never
   authorizes automatic resend. Send after this turn retains an
   editable, cancellable, reorderable message until a completed turn permits admission.
   Delegate waiting is not completion. Cancel ends the response. System maintenance
   uses pause/resume internally; the bundled chat UI offers no manual Pause/Resume
   controls. Existing paused work remains cancellable. These operations keep
   [Constellation's execution meanings](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/work-continuity.md#execution-controls)
   through AP4. Maintenance progress reflects the execution owner's acknowledgement,
   never an agent's prose. During a pending maintenance pause, steering remains
   available until the execution owner closes admission
   for the actual handoff; a later instruction is retained with a clear status.
   Cancellation also holds queued automatic delivery until an explicit queue
   action; sending one held item does not resume the rest. Waiting messages survive
   closing the client, while unsent drafts remain private to their originating client.
   The existing `conversation.stop` method and saved Stop revisions map to
   cancellation, not durable pause; public/persisted compatibility is separate
   from the bundled control's label. Keep service Stop and other unrelated uses.
   System pause/resume requires the agent's qualified support; do not substitute
   cancellation or forced termination, or resume an earlier manual pause without
   its authority. Broken: Detach cancels work, Cancel claims to undo effects, or
   an update loses its continuation. Affected: operators and observers.

4. **CX4 — Put ownership at the point of action.** A blocked composer shows its owner
   and explicit Continue here action, preserves the draft and remains blocked while
   acquisition is pending or fails. Successful acquisition alone never sends the draft.
   Broken: a distant banner is the only cue, or dismissing it enables a conflicting writer. Affected: users switching standalone and connected hosts.

5. **CX5 — Preserve meaning while revising history.** Earlier-message editing offers an
   explicit fork or replacement continuation when supported; abandoned history and artifacts
   remain inspectable. A revision does not undo or replay tool effects. Pending delivery must be resolved before editing its command.
   Broken: editing silently forks, destroys retained evidence or races an uncertain send. Affected: users correcting their instructions.

6. **CX6 — Show work where it happens.** User-initiated noninstant actions change
   state immediately. Routine background refresh retains useful content silently
   and preserves layout. Initial loading and failures remain distinguishable and actionable.
   Dialogs dismiss by outside click and Escape, preserving recoverable drafts; dismissal never approves, cancels accepted work or bypasses a blocking state. Feedback is keyboard-accessible and not color-only.
   Update status describes the current installation, current operation and
   currently checked update. Historical failures never require acknowledgment
   or create a queue of notices to clear. An earlier failure matters to the
   next action only when its owner establishes a current dependency, such as an
   unfinished replacement or uncertain effects. Original outcomes remain in
   deliberate diagnostics; a healthy current installation does not turn an
   earlier unsuccessful attempt into a success.
   Successful retry replaces the corresponding failed state in ordinary chat,
   banners and badges. Earlier diagnostic details remain in logs or deliberate
   reporting views, without another dismissal task for the person. During a
   current failure, show one concise explanation and useful next action rather
   than stacked technical warnings. A later or unrelated unresolved problem
   retains its own current state; historical success cannot hide it.
   Broken: a pressed control looks idle, a refresh silently blanks options, or a dialog requires its X. Affected: all interactive users.

7. **CX7 — Keep capabilities intelligible across surfaces.** Shared concepts and action
   meanings survive different layouts. Configuration uses CS5–6. Artifacts retain identity,
   label and a usable reference; unsupported rich/device actions are explained with an available handoff. Agent actions use the same authoritative operations.
   Broken: a terminal silently loses an artifact or a client-local shortcut grants different authority. Affected: people and agents changing interfaces.

8. **CX8 — Minimize interaction cost without overwhelming the interface.** Treat UX
   like golf: fewer strokes to achieve the intended result wins, provided choices
   remain understandable and accessible. Expose small, frequently used choice sets
   directly; reserve disclosure for large sets or uncommon complexity. Apply
   reversible preferences immediately. Explicit submission remains appropriate for
   drafts, credentials, destructive actions and actions with external effects.
   Removing a click must never remove required authority, meaningful feedback or
   recovery. Evaluate the whole journey, including menu opening and repeated setup,
   alongside cognitive load and keyboard/focus behavior. Frequently used actions
   may appear on independently scrolled surfaces when that avoids return travel;
   their labels and behavior remain consistent.
   Everyday journeys serve non-specialists: use plain, outcome-oriented language,
   useful defaults and familiar controls. A routine preference change does not
   require a second decision about persistence, storage or synchronization.
   Uncommon targeting and customization remain discoverable through secondary
   controls. Where a whole-page source choice is offered, keep the same settings
   UX in either source and identify the active source once rather than repeating
   storage controls or exception badges beside every setting.
   Remove redundant controls before adding a disclosure. Keep an uncommon
   option beside its feature when people need that context to make the choice;
   put cross-cutting settings in one discoverable place and link to it where
   needed rather than requiring an app-wide expert mode to change one option.
   Lower detail levels may hide explanations and technical diagnostics, never
   the current state, required decisions or recovery actions.
   Disclosure is not hover-only or icon-only without an accessible name. Readable
   text, usable targets and responsive reflow are required; neither excessive
   whitespace nor shrinking text substitutes for a coherent hierarchy.
   When naming the product in consumer-facing UI and copy, use **Amplifier**,
   not **Amplifier Unified** or **Unified**. This includes setup, pairing,
   status and recovery; for example, “Link another Amplifier.” Keep user-chosen
   instance names intact. Technical identifiers such as the `amplifier-unified`
   command and repository name remain unchanged.
   Broken: two clicks to choose between two finishes, an unnecessary Save after a
   harmless preference, a scope selector beside every everyday setting, or a
   crowded screen that makes the shortest path harder to find.
   Affected: everyone completing routine tasks.

## Not in v1

Identical widgets, compulsory voice/video/canvas rendering in a terminal, or a new runtime.
The exact pause/resume and forced-termination support matrix remains with runtime owners;
CX3 forbids misleading equivalence while that work is incomplete.

## How the kit checks it

Use the [acceptance journeys](../docs/clients/development-plan.md), with browser and actual
terminal evidence, delayed responses, failed/unknown delivery and keyboard operation.
For interaction changes, record the entry point, intended result, before/after
action counts, and any justified disclosure or confirmation. Check keyboard
equivalence and discoverability; few clicks alone do not establish good UX.
When navigation replaces or disables a focused control, verify where the next
keyboard action starts; move focus again before a delayed result arrives and
verify that the result does not override that newer position.
For settings, exercise an ordinary value change, finding a less-common option,
switching a supported Global/browser source without changing the other set,
and recovering from a failed save. Check
the actual layout at narrow widths and enlarged text, not only control presence.
At the lowest supported detail level, verify that a person can notice a failed
action, understand what happened and recover without switching to a higher level.
Document/link checks establish structure only; ratification establishes no implementation verdict.

## Open questions

Which rich-artifact handoffs are required for the first connected TUI release?
Which existing names should be normalized without making platform commands unfamiliar?

## Changelog

| Date | Change | Basis |
| --- | --- | --- |
| 2026-12-15 | Clarify CX1 focus continuity during keyboard navigation and CX8 progressive disclosure and lower-detail recovery boundaries. | Product-owner direction from accessible UX review; observable UX requirements across clients, not an implementation verdict. |
| 2026-11-30 | Clarify CX6: explicit review can close an eligible historical update notice while preserving failed evidence and current safety gates. | Product-owner request to clear a diagnosed historical component warning without claiming recovery. |
| 2026-11-23 | Clarify CX8's consumer-facing product name: Amplifier. | Product-owner direction during linked-instance design. |
| 2026-11-10 | Clarify CX8's consumer-accessible defaults, secondary exception controls and readable hierarchy. | Product-owner appearance review; observable UX requirements, not implementation acceptance. |
| 2026-10-20 | Identify desktop consumers and DC; preserve CX1–8. | [Desktop coordination record](../docs/clients/desktop-clients.md). |
| 2026-10-20 | Apply the accepted Home/sidebar UX amendment. | [Product-owner decision](../docs/ux/decisions/20261020.md). |
| 2026-10-13 | Add CX8: interaction economy without clutter or lost authority. | User direction: UX is golf; minimize strokes. |
| 2026-10-02 | Ratified for implementation; exclude amplifier-agent as the native backend. | User approval of the plan and direction; implementation evidence remains separate. |
| 2026-10-02 | Link target protocol owners; preserve existing experience promises. | [Architecture direction](../docs/architecture/README.md). |
| 2026-09-20 | Initial draft, CX1–7. | User journeys and current implementation assessment. |

## Storage measurement scope

Automatic workspace accounting includes registered strict descendants of the
configured workspace root and app-managed workspace files. A remembered session
working directory is not authority to recursively measure its containing home,
volume, or parent directory. Do not enumerate the configured root wholesale or
require a project to have a session before counting it. External project files
are excluded from this view; their retained conversation history remains in
Session data. State the scope and configured root in the UI. A changed root
invalidates prior scan cursors and reuse; measurements never authorize deletion.
