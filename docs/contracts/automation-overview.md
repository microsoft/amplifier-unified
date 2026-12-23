# Everyday automation overview and schedule recovery

Ratified for the October 17, 2026 user-approved automation work (#277, #679).
This extends the existing chat-owned schedule contract; it adds no independent
global executor or transfer of authority between chats.

The everyday Automation entry reads a bounded, on-demand page of saved schedules
from the scheduling ledger. Each row identifies its owning chat, saved instruction,
next occurrence and current state. Due does not mean admitted or completed. A
missing owner, stopped owner, changed configuration and an uncertain prior run
remain distinct. Browsing neither loads conversation histories nor starts workers.
Refresh is explicit; there is no new polling loop. Create/manage opens the existing
owner-local schedule controls and preserves other clients' selection and drafts.

### Approved Option B presentation (October 19, 2026)

The user selected **Upcoming & attention** and requested implementation in an
isolated instance. The overview leads with the next enabled occurrence **on the
loaded page**, then separates schedules needing attention from the other rows.
It does not claim a complete agenda or global attention count from a bounded
page. Cancelled, paused, blocked and uncertain work must not display a stored
due time as an enabled future run. Last-run outcome stays separate from schedule
state. Empty views omit pagination and give one clear creation entry.

Create and Open owning chat use the existing `chat-work` route, focused on the
owner's schedule controls instead of the general work configuration. The owner
is explicit before review. The registered `runtimeDraft.section=schedules` target
selects this same `chat-work` route and direction tab; it starts no execution.
Manage saved task returns to the existing task controls when a same-task
schedule lacks an active objective. Unsaved schedule details stay local to that browser
tab and owner; cancel/back may retain those details, but never an activation
preview, including when Advanced navigation merely hides the schedule page.
Explicit Create selects a new-schedule draft, never the retained edit of an
existing schedule. New and existing-target drafts remain separate in that tab;
Open owning chat and Review may reopen retained edits but cannot retain approval.
Editing or a changed owner binding invalidates review. A save consumes
its one-use preview before awaiting the receipt; an uncertain response does not
leave an automatic replay path. Other clients' selection and drafts are unchanged.
These presentation changes add no scheduling authority, persistent schedule
metadata, background polling, new executor or change to the rules below.

A person may review an existing **new-task** schedule directly in this overview
when its owner has exited. This is a host-owned human action, not peer-agent repair
authority. Preview reads the owner's current workspace/bundle/model without warming
the old worker, displays the unchanged prompt/timing/destination and current
workspace/bundle/model, and binds exact schedule, execution and stop revisions.
Confirmation resumes future occurrences only. An owner explicitly stopped by the
user requires an additional explicit acknowledgement; a worker error is not Stop.
A subsequent Stop, configuration edit, assignment suspension, missing workspace,
or stale revision refuses confirmation/admission. Unknown prior work must first
be reconciled through the existing evidence controls, never automatically replayed.
Same-task schedules still use owner-local task review; this feature does not
restart their failed task or infer that its work is safe to repeat.

New-task execution uses reviewed saved configuration to create a fresh target and
does not require inference or warming in the owner. The source remains stopped or
failed; reauthorizing future scheduled targets does not resume its old generation.
Standing Full access also permits this exact owner-local preview and future-run
repair without a browser or human message. A fresh trusted system request names
the canonical calling owner and carries no native binding; it may deliberately
cross the saved owner's Stop under current Full without acknowledging as a human.
The receipt labels `fresh_system`, actual system origin, crossed Stop and captured
Full/source revisions. The owner stays stopped; only new future targets may run.
A currently admitted Full native root or child may repair its own non-stopped
chain, retaining its real native actor. A stale or stopped native binding cannot
become fresh merely by declaring system origin or supplying `acknowledgeStop`.

Capture, exact preview comparison and schedule commit share the existing owner
lock. A Stop or configuration change after preview invalidates confirmation;
subsequent effects check the captured witnesses. Full off/on does not revive the
saved capture. Exact completed retries only return the original receipt after
revocation or Stop. This changes neither prompt/timing nor the destination kind,
replays no old input and starts no source worker. Unknown runs still require
separate evidence reconciliation; a fresh Full system may record that finding for
a stopped owner without restarting it or renewing the original run authority; same-task repair remains its existing task flow.

Existing peer handoff rules in [schedule-repair-handoff.md](schedule-repair-handoff.md)
are unchanged. Account/credential selection is not rewritten by recovery.

New-task schedules bind workspace/location, bundle, and model selection rather
than hashing or freezing the owner's compiled mount plan (`effective-configuration.json`).
Routine app or bundle updates (updated built-in agents, hooks, or tools) do not
invalidate active new-task schedules; each occurrence boots cleanly on the
installed bundle while preserving lightweight user controls from `control-state.json`.
Explicit review/recovery still enforces Stop, execution-folder moves, revoked
Full authority, assignment suspension, missing workspace, and uncertain prior runs.

Synthetic qualification must include a real due admission after recovery and a
checkpoint, separate from active readback. It does not reproduce the original
M365 incident, explain why that owner exited, or establish live-provider success.

A commissioned or scheduled new task inherits the source conversation's named
static Context Intelligence destination credential, such as `${TEAM_GRAPH_KEY}`.
The worker resolves it from its own configured environment when loading that
hook. A required name missing from that environment uses the ordinary startup
diagnostic. Empty optional references, destination filters, and local capture
continue to follow the hook's settings.

A literal in an older private plan cannot identify its original variable.
The creation receipt or new-task schedule preview warns when a configured
root destination loses an opaque key during inheritance. To restore forwarding
for new workers, set the named reference on the intended
destination in the source configuration and prepare that chat again. Review
the updated configuration for an existing new-task schedule if prompted.
