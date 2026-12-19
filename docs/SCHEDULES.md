# Scheduled continuation and monitors

Scheduled work appears beside the saved task under Goals & modes. It records a
concrete prompt, timezone recurrence, missed-run behavior, notification intent,
current task identity/revision, execution-folder revision, and the user stop revision. UI and app_control
share schedule.preview/create/list/read/update/pause/resume/cancel, plus report
and reconcile. `destination` defaults to `same_task`, which requires an active
saved objective. The explicit `new_task` option creates a fresh user-owned task
for each occurrence, with a reviewed title and `newTaskMaxTurns` (default 1).
Neither mode independently completes the original objective.

Preview shows future local/UTC occurrences and the exact saved instructions. Its
hash binds timing, prompt, policies, task revision, execution-folder revision and stop revision. UI activation
is an explicit user action. Under Ask, agent activation must cite the actual user
message or voice transcript requesting scheduling; agent-authored user-role bubbles and
question-answer receipts are rejected. The authorization snapshot and source
hash survive history paging/restart. New task corrections, an edited source, or
user stop intent or a changed execution folder require visible review with current authorization. No pending
question counts as schedule authorization or tool permission. Required linked
questions gate dependent scheduled work; optional questions do not globally pause
independent work.

Standing Full access authorizes owner-local create, update, normal resume and
reconciliation without a human message or connected browser. A fresh agent call
validates the actual mounted root or child; an explicit trusted system caller
retains system attribution without inventing a native generation or human input.
The schedule stores that actor separately from its canonical conversation owner,
with the exact access, native owner, workspace, execution and Stop revisions.
Normal turn/child completion and host restart do not revoke accepted future work.
Changing Full off and on does not renew an older capture. Stop, source moves,
assignment suspension, configuration changes and exact task revisions still fence
future effects. An old stopped actor cannot capture new schedule authority.

Exact command retries return their original receipt without preparing a runtime
or requiring renewed authority. Changed intent or another owner cannot borrow the
receipt. New reconciliation requires current Full or the existing attributable
post-run human finding; it preserves the original run and its authorization receipt reference and does not
resume, replay or independently verify the reported evidence. Existing human
peer-repair handoffs remain separate. For an exited new-task owner, Full also
permits exact future repair through `schedule.repairPreview/repairResume`; only a
fresh explicitly identified trusted system request may cross owner Stop without
a human, never an old stopped native chain. See [automation recovery](contracts/automation-overview.md).

The reusable [policy/store](https://github.com/bkrabach/amplifier-platform-scheduling) is authoritative for
due identity and leases. The app runs one lightweight owner loop, checks existing
task state, global update/stop state and questions, writes a durable submitting
receipt, then uses internal schedule.submit. That worker control checks the
exact task revision/status under the ordinary command lock just before queueing
input. It releases the lock after input admission, never after model execution or
permission waits. The public runtime.control action cannot invoke this internal
path. Normal tool approval hooks still run on every execution.

While due work waits for worker startup, the host periodically renews its
current, unexpired lease. If renewal misses the deadline or another host takes
over, admission checks still prevent further effects. A startup rejection that
leaves the schedule needing review qualifies for a failure notification.
Ordinary missed occurrences skipped by their saved policy stay quiet.

When the saved configuration for a new task changes, the due occurrence appears
in run history as skipped before start. The schedule enters review. Its notice
names the changed configuration categories when those are known and asks the
owner to review the schedule. It retains the existing notification preferences.
No worker is started and the blocked occurrence is never replayed. If the
missed-run policy already skips that occurrence, it remains quiet. A recurring
schedule still holds future work for review. A missed one-time schedule finishes.

For `new_task`, preview also binds a hash of the source's effective configuration,
provider/model/effort selection, budget settings, bundle, and execution workspace.
The UI displays the workspace, bundle, model and turn cap before activation.
Due execution rechecks this configuration and the source stop/execution revisions.
The source objective is independent: its pause or completion does not pause a
separately authorized new-task schedule. Pause/cancel the schedule to stop future
creation; a source conversation Stop still requires schedule review.

Each new-task occurrence first durably reserves a deterministic conversation UUID
in its `creating` receipt, then uses shared `session.create` with `select:false`
and reviewed configuration inheritance. This copies configuration through the
existing private override mechanism, never transcript, task/goal, execution
receipts, approvals, usage, or workers (and source session-scoped file grants remain constrained by the destination's configured file-access policy). For
managed chats, inherited file-access allowlists and working directories under the
source managed folder are rebound to the freshly allocated destination folder,
while inherited deny paths retain the original source denials alongside the
rebound destination paths; pre-mount baseline checks project the destination's
canonical host file-access policy so mounted admission stays aligned without
weakening drift detection. Shared `task.create` records the fresh
objective and finite turn cap; its identity/revision is saved before scheduled
input admission. Recurring occurrences have distinct destinations. Creation or
submission uncertainty retains the reserved UUID and requires inspection and
explicit reconciliation; it never automatically retries creation or input.
Shared creation command receipts deduplicate the exact command, and another
command cannot overwrite that identity. Source/destination Stop, revoked Full or configuration changes winning conversation
creation, task-control admission or scheduled input admission produce a skipped
run, retaining any already confirmed creation. Uncertain effects remain unknown.

Run receipts remain owned by the source schedule. The exact destination can read
that schedule's history and report its own run (`schedule.list.incomingRuns`
exposes this relationship), including prior monitor values;
it cannot mutate the source schedule or report a sibling destination's run.
Generation/worker outcomes settle the source-owned receipt. The UI exposes the
reserved destination and a link once creation is confirmed. Existing browser
selection and draft remain unchanged until the user follows that link.

The chosen conversation receives a stable input ID and labelled schedule
message, preserving selection, drafts and task identity. Session interruption
revision is captured in the receipt and checked again under runtime admission;
a stop that wins this boundary produces an explicit skipped run. Ambiguous
handoff, runtime exit, or scheduler restart leaves unknown, never automatic replay.
Pause/cancel prevent future runs; currently admitted work may finish. Reconcile
records an attributable finding that a run completed or was abandoned without replay;
future scheduling still requires separate review/resume. The app must be running
for due checks; on restart the chosen missed-run policy applies.

A monitor can report actual compared values (up to 64 KB), an explanation, and
changed/unchanged. Stored-value comparison takes precedence over the reported
claim. Its source is labelled `compared_reported_values`; without values the
source remains `agent_report`/`system_report`/`user_report`, which is not proof. Unchanged reports
stay quiet under the changes policy. Initial compared values, confirmed changes,
or failures notify according to the saved intent; normal app notification/privacy
settings still govern delivery. The in-app notice is saved under the occurrence's
stable ID before its decision is committed. Optional external delivery follows the
commit, so an interruption may prevent an external alert without duplicating it. Ordinary
assistant blocks from scheduled inputs do not emit separate generic notifications.
Mixed generations containing a manual input retain normal completion notifications.
A monitor temporarily suspends the goal continuation loop through delegated
reports until session idle; it then restores only the current task revision. A
new correction wins restoration, and a user pause keeps the goal disabled.

Generation completion settles a scheduled run, not its task. Active delegated
jobs must report terminal outcomes before the run settles. Runtime death or
interrupted worker evidence remains unknown. History/failures are bounded and
available through schedule.read; the optional P01 operations registry projects
these authoritative receipts read-only without a second journal.

Validation uses fixed clocks, DST gaps/folds, missed policies, ownership/restart,
CAS/idempotency, scope/provenance rejection, quiet comparisons, task corrections,
required questions, stop winning admission, and the actual loop-live input queue.
The Chromium fixture exercises the real app/controller/store with deterministic
provider work. Live provider behavior, physical voice and deployment are not
claimed by that fixture. Source composition and release remain integration work.

New-task validation additionally covers no source objective, independent source
pause, exact configuration hashes, mode changes, UI/agent provenance, recurring
distinct destinations, wrong-session report rejection, creation/admission failure
boundaries, and full host restart with no replay. The new Chromium fixture uses
production host/worker/loop execution with a deterministic local provider and two
real scheduled generations. It makes no paid calls and does not claim remote
provider acceptance; same-task configured-provider evidence remains separately
attributed in the Work parity handoff.
