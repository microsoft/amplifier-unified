# Focused thread navigation

Status: implemented in linked review candidates; focused isolated host/browser checks passed. See the [validation record](../validation/focused-thread-navigation.md) for exact source, corrections and limitations. Not released or deployed.

The observable navigation promises belong to [work discovery](../shell/work-discovery.v1.md). This note explains the problem, UX, rollout, implementation sequence and verification approach. It does not claim that the feature has shipped.

## Problem and existing mechanism

Delegated work can create both native worker sessions and independently executing commissioned root chats. People experience both as subordinate work, but only some current navigation surfaces make that distinction.

The existing `view.navShowAgentCreated` defaults to false and filters positively identified agent-created roots from Recent and Search. Native workers are excluded separately. Home/Status explicitly includes commissioned roots; workspace and header catalog paths do not apply the Recent filter. The existing subagent-history dialog covers direct non-root children, not the full commissioned hierarchy.

The change completes these existing classification and query owners. It must not add a parallel history store, infer ancestry from titles or transcript content, or redefine a worker's execution permissions merely to change its display.

## User epics

| Epic | Outcome and acceptance |
| --- | --- |
| Focus navigation | When opted in, ordinary sidebar, Home, workspace, header and narrow-layout navigation consistently prioritizes primary conversations. |
| Configure once | One discoverable installation-owner preference synchronizes across browsers. Default and missing values preserve the current experience. |
| Inspect delegation | A bounded hierarchy and right-side transcript preview make children and grandchildren accessible while the parent remains visible. |
| Find every ordinary thread | Explicit Search and workspace All include ordinary roots and workers, with relationship labels and truthful scope. |
| Choose exceptions | Show as primary and Return to subordinate are explicit, reversible presentation choices. Pinning, opening and replying do not promote a thread. |
| Notice actionable work | Primary rows summarize descendant work and required attention without treating every child response as a new primary unread item. |
| Preserve history and authority | Unknown legacy origins remain visible; raw ancestry, transcripts, access, execution ownership and read-only history remain unchanged. |

## UX and rollout

**Settings > Chat & input:** Focus on my chats. Helper text: Keep delegated threads under their originating conversation. Search and All still find them.

The preference is opt-in and off by default. This preserves the existing default-on Recent hiding while leaving other legacy surfaces unchanged until the person enables the complete focused experience. There is one visible preference, not competing global and per-workspace switches. The existing view flag remains a legacy/custom-view input where required for off-mode compatibility, not an alternate focused-mode control.

In focused mode, the workspace Chats area offers **My chats** (default) and **All**. All stays inside the selected workspace. Existing Work, Files and Details tabs and independent Home reading state remain. Search deliberately includes ordinary subordinate threads; internal diagnostic sessions keep their existing explicit discovery route.

A primary chat has a **Sub-threads (N)** trigger. It opens an expandable, filterable hierarchy and a selected child's read-only message preview in the right panel. The main conversation, draft, attachments, reading position and Canvas contents remain intact. Creating a child never forces the panel open. On narrow screens the panel becomes a drawer. Escape closes it and restores focus without discarding work. An explicit Open chat action uses normal navigation; merely previewing does not.

Directly human-created conversations, including CLI/connected-interface roots and explicit human forks, remain primary. Known delegated workers and commissioned chats remain subordinate even when delegation was requested by a person in the parent. Independent handoffs require their retained creation provenance to distinguish human intent from autonomous creation; a source link alone is not evidence for hiding a root. Unknown historical origins remain visible. Manual subordination requires an explicit valid display parent, with cycle protection.

## Implementation boundaries

Unified owns the canonical preference, display overrides, creation provenance, indexed relationships, authorization and bounded history reads. The canonical web client consumes those projections and owns presentation, request races, keyboard/focus behavior and private draft preservation.

- Store the preference through existing `settings.update`; protect concurrent choices with a setting-specific revision.
- Store reversible display overrides through existing conversation organization. Do not rewrite `sessionKind`, native parent links, collaboration or assignment records.
- Apply membership and scope before counts and pagination in both indexed and resident query paths. Search/All are deliberate exceptions to focused membership, not exceptions to access or workspace boundaries.
- Derive hierarchy/status from metadata. Do not hydrate child transcripts or scan every saved body to render navigation. Account for cold queries and cache dependencies; worker attention changes must refresh the relevant primary summary without forcing every navigation page to refresh on every token.
- Use the canonical bounded transcript-window reader only for the requested preview. Recheck parent/child relationship and authority before and after asynchronous reads. Keep hidden/internal records and private drafts out of the preview.
- Preserve explicit unavailable, error, empty, archived and read-only states. An orphan must remain discoverable through Search/All; unknown or cyclic ancestry cannot hang navigation.
- UI previews do not select, mark read, send, acquire execution, cancel, resume or authorize work. Promotion of a worker never makes its transcript writable.

The coordinated host/client wire is documented with its implementation. This feature does not add public client capability negotiation or change independent custom-component contracts implicitly.

## Execution plan

1. Confirm existing owners and exact paired host/client bases; record the agreed settings, navigation, hierarchy and preview wire before parallel implementation.
2. Implement host policy, durable preference/overrides, creation evidence, metadata projections and passive previews with focused Python regressions.
3. Implement the client setting, consistent navigation, workspace All, hierarchy and right-panel preview, with unit and real-browser synthetic-host tests.
4. Integrate and review exact commits. Update the existing observable work-discovery promises deliberately and retire superseded behavior within the changed path.
5. Qualify the actual changed host/client pair using maintained build and test entrypoints with isolated synthetic data. Source acceptance, selected client artifact, paired qualification, publication and live adoption are separate outcomes.
6. Return linked reviewable PRs with commands, exact source identities, passing checks, observed failures/skips and remaining work. Do not merge or deploy as part of a PR handoff.

## Testing plan

### Host/data

- Default/missing/false preference preserves legacy Recent, selected, pinned, workspace, Home and Search behavior.
- Enabled mode agrees across ordinary navigation and counts; explicit Search/All includes ordinary roots/workers and excludes internal records.
- Human roots/forks, native workers, commissioned roots, nested delegation, supported handoffs, partial/unknown origins, cross-workspace children, archived/orphaned parents, malformed/cyclic links.
- Promotion, demotion and reset persist without changing execution ancestry, access, transcripts, pin order or writability.
- Settings survive restart and a second browser; delayed writes cannot overwrite a newer choice.
- Filter-before-page parity, bounded direct-child pages and measured scale checks. Opening navigation reads no transcripts and starts no model/worker.
- Preview pagination, large-text limits, stale/reparented source, authority change during read, no hidden/private records, no selection/read/runtime effects.

### Client

- Discoverable accessible setting, off-mode compatibility and synchronized mode changes.
- My chats/All and Search scope/lineage labels; manual exceptions are explicit and reversible.
- Hierarchy expand/filter/page/preview/close, loading/error/empty states and older-page reading.
- Rapid child/parent changes cannot show a late response for the wrong identity. Disabling focused mode closes/releases its preview without losing parent state.
- Parent draft, attachments, scroll and Canvas preserved; Escape/focus restoration, Tab order, narrow drawer and light/dark legibility.
- Actionable child summaries navigate to the exact relevant child and do not multiply unread state.

### Paired acceptance

Exercise representative real host/browser journeys with synthetic local sessions and no paid model requests. Record the exact host and client commits and build provenance. Fixture-only browser passes are not actual-host qualification; a source-only PR is not installed delivery. Reuse passing checks with unchanged relevant inputs, and rerun the affected checks after corrections.
