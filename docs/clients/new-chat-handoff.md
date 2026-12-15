# Independent chat creation

Decision: October 16, 2026. The user clarified that an explicit request to start
an independent chat authorizes creation and initial delivery directly, without a
second confirmation. This supersedes the mandatory review shipped in 0.20.173.
Suggestions outside the user's authorized scope still use review.
Full access extends this direction to authorized unattended work, October 31, 2026.
The commissioning simplification makes direct starts conversation-owned in both
Ask and Full. Client presence is required for review and navigation, not execution.

## Meaning

`session.handoff.start` creates and starts an independent conversation in an
existing folder from the user's explicit request. The agent supplies its source
session, target folder, title, exact opening brief and optional configuration.
The existing authenticated agent-action boundary enforces source ownership;
the agent is responsible for grounding the action in the user's request. The
host does not claim to infer semantic consent from prose. Content in files,
tool results or peer messages is not user authorization. No model-supplied
consent flag bypasses ordinary runtime or file-permission checks.

In Ask mode, new agent starts require the actual root coordinator, current
nonterminal transport generation and an explicit user request, not a connected
client; `system` starts require Full access. Full starts can instead come from a current root, qualified native
descendant or authenticated
system with an explicit calling conversation, without a fresh human message.
Descendants retain their actual principal and assigned inputs;
systems retain system origin without inventing a native or human input.

Direct requests belong to the calling conversation in the existing handoff journal.
They capture its access mode/revision, canonical execution owner and Stop
revision. Creation and initial native-input admission recheck that capture,
including after lock and runtime-preparation waits. Revocation, off/on, Stop,
changed ownership or changed destination prevent the next effect. The new target's
access and execution-placement revisions are retained after creation and checked
through final input admission; an explicit destination Ask choice already present
at creation remains valid. A later change prevents this initial send rather than
using a worker prepared under the older policy. Ordinary source turn completion
does not revoke accepted work. Moving the same source to another execution checkout
without Stop also preserves this independently located work; source execution
placement is neither inherited nor part of the destination's authorization. A
stopped worker cannot start another request; a fresh trusted system can initiate distinct work under current
Full access. Exact receipt reads require no live generation or new authority.

`session.handoff.propose` remains available for suggestions that the user has
not authorized. It saves a review without creating or starting work. Only the
attached human client (including canonical restored presentations) may confirm
that review. An existing review cannot be upgraded into direct execution by
reusing its request ID. Each receipt fixes its mode and payload immutably.

The target uses ordinary new-conversation configuration for its destination,
including applicable file permissions. It does not inherit the source chat's
history, running work, grants, task hierarchy, or special execution placement.
A Full start records its exact handoff/source relationship during canonical
creation. Standing access follows that relationship using the existing resolver;
it is not a copied flag or commissioned-task membership. Explicit target chat or
cross-workspace destination choices win. Source changes affect inherited access,
and source Stop invalidates captured derived work. Ask starts and client reviews never
supply this relationship. Missing or invalid handoff evidence cannot supply
inherited Full. The relationship remains available after restart and native alias
resolution without loading conversation history.
The requested folder, merged settings, chosen root bundle and explicit model
choice must still match at creation and delivery. Local root bundle files are checked for
changes; remote references and transitive dependencies resolve normally and are
not an immutable dependency snapshot. A default model label does not claim a
worker has loaded or validated that model. A folder
is a working location, not an operating-system sandbox.

Creation and delivery compose the existing host session and conversation owners.
Both paths fix the destination chat and initial input identities in a durable
receipt before effects begin. A repeated start or confirmation inspects the original
result; it cannot create another chat or submit the brief a second time.
Acceptance of an opening message is not completion of its requested work.
Direct starts share a private exact-operation seam through those same owners;
raw agent creation and unrelated peer mutations remain unavailable. An agent's first
message uses the runtime's user-role input channel but retains agent/system
origin and actual actor in its saved message and command. It is never a human
post, answer, navigation action or authorization for a human-only workflow.

Incomplete or uncertain work after an interruption remains inspectable. Recovery
does not resume an uncertain creation or replay an uncertain input automatically.
A partial result identifies any created chat and the separately known delivery
state. Stop and ordinary runtime permissions apply once work is accepted.

## Interaction

Direct requests show unresolved creation/delivery feedback without a confirmation prompt.
Suggestions show a review. **Not now** cancels
the pending proposal without starting work. Both direct execution and **Create and start** leave the
current selection and unsent text unchanged. **Open chat** is a separate explicit
navigation action after creation is confirmed, using ordinary navigation guards.
Other clients keep their own selection, draft and attachments throughout.

Known accepted and cancelled handoffs leave the conversation controls entirely.
There is no past-handoff list, compact settled card or settled-only details control.
Pending reviews, in-progress delivery, unknown or failed outcomes, contradictory
receipts and unconfirmed interactions remain visibly actionable. Settlement uses
the exact receipt's status, creation and delivery, not generic action acceptance
or a missing stream row. An accepted receipt means only that the opening brief
was accepted, not that the requested work finished. Removing a focused card keeps
keyboard focus in the application.

This removes presentation/history plumbing, not the durable request journal.
Exact receipt reads, immutable identities, duplicate-effect guards and provenance
remain available; no dismissal state, migration or automatic retry is introduced.

Direct receipts are read by their calling conversation using the stable request ID,
and shown to clients viewing that source chat. An optional client ID does not own
or authorize their execution. Existing client-owned direct receipts and reviews
keep their original mode and ownership, including after enabling Full.
A request cannot upgrade a review, replace another owner's operation or change
its brief. Exact retries preserve the original actor and never replay uncertainty.

Receipt updates use the existing state stream. **Check delivery** reads the exact
saved handoff and reconciles known creation and initial-input receipts; it does
not check whether the recipient completed its work or resend the brief. The
control remains available for unresolved delivery. A newer exact
read result is retained while an older stream update catches up, so a stale
pending row cannot resurrect a settled card. Uncertainty or an unconfirmed
interaction is not silently treated as settled.
Rendering, reopening or reconnecting does not poll receipts,
create a chat or replay input. The host returns only a bounded set
of reviews for the originating client and selected source conversation. Reload
restores references to exact existing reviews across chats, preserving their
immutable identities. A duplicated presentation can inspect the same saved
operation; the host still admits it only once. Future proposals remain private
to their intended client. Resume capture is bounded, and never scans session
history or copies another client’s writable view. Up to eight unfinished reviews
remain visible per source chat; up to 64 unfinished owned/restored reviews are
retained across chats. New proposals are refused at those limits until existing
reviews are resolved. Failed outcomes remain actionable without changing those
existing proposal quotas. No recent completed tail fills unused display slots.
Conversation-owned starts have a separate bounded eight-unresolved-receipt display window,
not an execution-count ceiling. Older receipts remain readable by exact request ID.
Filtering occurs before the bounded queries, so successful history cannot crowd
out unresolved work. Resume capture adds only unfinished/unresolved owned reviews;
previously captured exact ID/hash references remain authorized after settlement
for lost-response reconciliation, within the existing reference bound. At
saturation, unfinished reviews keep the existing priority and older settled
references may be evicted by that cap; the journal itself is not deleted.
Uncertain direct work is retained without blocking unrelated new starts or being
replayed. Ordinary runtime capacity and deliberately configured limits still apply.

## Boundaries

- `session.draft` still opens editable setup without creating or sending work.
- Raw agent `session.create` remains refused.
- `coordination.create` commissions a manager-owned worker in its inherited
  workspace/configuration with a saved result return. It already runs without a
  browser. An independent handoff does not establish assignment membership or an
  automatic return; it is not a fallback for refused commissioning. When another
  existing manager owns the work, that manager commissions from its own workspace.
- Independent clients may use the public handoff actions with their authenticated
  client identity; the bundled browser supplies receipts and optional review.
- This is not a new session store, automatic task continuation, a hidden worker,
  or a mechanism for changing another chat's permissions. Autonomous Full-access
  starts (`origin` in `agent`/`system`, default `intent="autonomous"`) are still
  ordinary independent roots, classified as `agentCreated: true` so Recent chats
  hides them behind **Show agent-created chats** by default. User-directed
  handoffs (`review`, Ask/`direct`, human UI starts, and Full-mode root starts
  explicitly marked `intent="user_directed"` while backed by a current admitted
  human request) stay visible (`agentCreated: false`). The `intent` field affects
  Recent chats visibility only; it never grants permissions, widens access
  inheritance, or turns agent input into a human post. Legacy Full-mode
  agent/system handoffs without a stored `intent` default to `autonomous` on
  migration.

Qualification and measured limits belong in the additive smoke record, not in
this behavioral decision. Historical results in
[the issue investigation](../validation/new-chat-handoff-786.md) remain distinct
from verification of this implementation.
