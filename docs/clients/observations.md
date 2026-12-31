# Optional client observations, version 1

These resources extend the existing [HTTP/SSE client contract](live-sessions.md).
They serve authenticated web, TUI, native and API clients; no replacement
transport or AHP/ACP adoption is required. They do not start a polling task,
subscribe a browser, hydrate history, submit input, or acknowledge attention.

## Discover and attach

Attach with protocol version 1 and `includeState:false` to avoid receiving the
browser state. The response adds `hostIdentity` (stable for the host's data
location), `hostInstanceId` (changes on restart), and
`capabilities.observations` with `version:1`, resource URLs, `maxPageSize:200`,
`conditionalRequests:true`, and `incrementalCounts:true`. The existing
`X-Amplifier-State-Transport: delta-v1` attachment also omits browser state.
Existing clients that omit both retain their previous attachment behavior.

The minimum compatible observation protocol is the advertised capability
version 1, independent of the application release number. An older host may
reject `includeState`; retry attachment without that optional field and with the
existing delta-v1 header. If the capability is missing, a version is unsupported,
or a resource returns 404, disable observation features and keep supported
session commands available. Never infer observation support from the product
name. Ignore unknown additive fields and display unknown notice kinds as generic
updates; never infer permission or automatically act on them.

Use an existing owner-authorized authenticated connection and verify TLS. Client
IDs distinguish presentation, not authority. This slice adds no scoped credentials
and must not be advertised as least-privilege device access. Public native-client
enrollment is a separate delivery slice described below.

## Collections and continuation

`GET /api/sessions?view=observation` and `GET /api/attention` return
`{revision, items, nextCursor}`. Each response holds at most `limit` items
(default 100, range 1–200). Supply `cursor=<nextCursor>` with the same filters and
limit to continue until `nextCursor:null`. A page can be empty with a non-null
cursor when a selective query reaches its scan budget; it is not the end.

Order is retained catalog order, then canonical per-session notice order
(questions, manual unread, completion, session error, approvals). It is stable
within a revision. Cursors are signed and bound to the collection, complete
normalized query, page size, host instance and a coherent public-facts snapshot.
Sessions, attention and activity have independent semantic revisions. Drafts,
layout and transcript-only publications preserve those revisions and ETags.
Membership/filter/lifecycle changes update sessions; notice content, fingerprints
and acknowledgements update attention; changes to roles or actual counts update
activity. A new first-page request sees current facts.

A continuation reads its original snapshot even during sustained real changes.
Its revision describes that snapshot, not a guarantee that the host is unchanged.
Each unfinished traversal has a fixed ten-minute lease; reads do not extend it.
Leases are distinct per client, normalized query and generation. Retrying the
first page of that same unfinished traversal reuses its cursor and ETag. A new
first page after completion begins a new traversal; separate clients/queries
can finish independently while sharing the same immutable snapshot.

A terminal response (`nextCursor:null`) releases that traversal immediately.
An obsolete snapshot is evicted once it has no unfinished readers. Retrying the
exact cursor that produced a terminal response replays that response for up to
30 seconds, subject to a 64-response cache per collection; only the terminal
page/count result is retained, not its catalog. Earlier cursors of a completed
traversal, evicted terminal retries, and expired continuations return `409
snapshot_changed`: discard accumulated pages and restart. Retry caches and
leases are reclaimed on the next observation request.

Each collection has its own limits of eight snapshot generations and 64 unfinished
traversals. Admission returns `503 observation_busy` only when those live-reader
limits are reached; existing readers can still finish. A busy session catalog
cannot exhaust attention or activity admission. Completed generations do not
occupy history slots for the remaining ten-minute period. Back off and retry only
the observation on 503; finish existing continuations instead of abandoning them.
Malformed, tampered, cross-query, or old-instance cursors return `400
invalid_cursor`; restart discovery and the collection. Unsupported/repeated
parameters and invalid limits are rejected, not silently ignored.

Cursor collections do not accept `offset`. The existing unfiltered
`/api/sessions?offset=0&limit=100[&workspace=...]` remains the legacy catalog for
older clients, with its existing `nextOffset` behavior; it is not a coherent
snapshot during mutations. New observation clients use the advertised view.

Both collections accept `scope=roots|delegates|all` (default roots). Internal
sessions are always excluded. Root/delegate classification uses the same
`is_top_level` helper as browser navigation, including independent forks. Counts
are per session; delegates are not rolled up into roots or double-counted.

Sessions additionally accept `workspace=<exact-host-path>` (up to 512 UTF-8 bytes),
`pinned=all|true|false`, and `activity=all|execution|preparing|loading|idle|active|active-or-pinned`.
Filters intersect. `active` is execution or preparation; `active-or-pinned`
includes pinned idle chats too. Returned fields are ID, bounded title, status,
role, pinned flag, `agentCreated` (true for commissioned roots, autonomous
Full-access handoffs, scheduled `new_task` roots, and explicitly tagged
automation roots; false for user-directed handoffs and human roots), and the
three independent activity flags. No transcript or workspace paths are returned
in this view.

## Activity and polling

`GET /api/activity[?scope=roots|delegates|all]` returns an exact ready summary:
`{revision,status:"ready",nextCursor:null,executionCount,preparingCount,loadingCount,
attentionCount,requiresActionCount}`.

- Execution means status working, running or stopping. Starting a runtime alone
  is preparation, not execution.
- Preparation means status starting, configuration busy, or preparation status
  preparing. It can overlap execution during a live configuration operation.
- Loading means historyLoading. It never implies execution or preparation.
- Attention counts unread covered notices, not distinct chats. Requires-action
  counts the subset requiring a decision, answer or recovery.

Lifecycle facts are shared with browser navigation. The UI may use a general
busy presentation for preparation, but the public execution count remains exact.

Large count scans inspect at most 4096 catalog/notice slots per request. Until
finished they return HTTP 202 with `{revision,status:"collecting",nextCursor}`
and **no partial numeric totals**. Continue with `cursor` and the same scope.
Each retained activity snapshot shares its on-demand accumulator across readers.
Drafts and transcript deltas neither discard partial counts nor restart them.
Genuine changes start a new revision for new readers; old cursors finish their
original exact totals. Ready counts are reused for that snapshot. No background
scan runs for hosts without an observer.

All resources return private, revalidated ETags. Send `If-None-Match` and retain
your observation on 304. Poll at most once per second while actively showing work;
back off to 5–30 seconds while idle/hidden and exponentially (with jitter, up to
60 seconds) on transport errors/503. Follow collection/count continuation
sequentially, with at most one request in flight per client. On 401 stop and
re-authenticate; on 409 replace the observation. Reconnection never replays
commands. Ordinary browser use adds no observation polling. A lightweight
invalidation subscription is a future extension, not a requirement of v1.

Page selection inspects at most 1024 candidate slots and returns at most one
page. Shared directory predicates run before page decoding; a read of active or
pinned chats does not decode every dormant summary. Continuation seeks into the
same ordered SQLite read snapshot, including a slot within a chat with thousands
of approvals. Up to 64 completed single-page HTTP responses may be reused by
query key while the directory's semantic revision and physical change stamp are
unchanged.

Coherent continuation pins a separate WAL read connection and frozen bounded
working-set overrides, pins, and read receipts. It does not hold the application's
write transaction or construct a tuple of every historical fact. Decoded summary
blocks contain at most 64 rows and are discarded as traversal advances. Activity
flags are aggregated from scalar directory columns; only owners of actual notices
are decoded for notice counts. SQL counts may inspect indexed metadata, but never
hydrate transcripts, start runtimes, or admit sessions to the working set.

Semantic generations remain independent for session rows, notices, and activity
counts. Transcript-only publications do not invalidate them. At most eight
snapshots per collection (24 total), 64 active leases per collection, and 64
terminal response retries per collection are retained. Completion closes a reader
once its last lease finishes; retry retains only the bounded terminal response.
Expired leases/readers are reclaimed on the next observation request, without a
background timer, and remaining readers close with the app. Snapshot metadata is
limited to the admitted working set and canonical notice inputs; public fact
blocks and responses omit private prompt, tool, and error bodies. No whole
transcript or full-library public-facts tuple is retained by a snapshot.

## Notices, acknowledgement, and commands

Each notice has a stable `id`, canonical `fingerprint`, `kind`, typed `target`
(with `type:session`, `sessionId`, and questionId/approvalId where applicable),
`requiresAction`, `read`, bounded title/summary, and `timestamp`. Timestamp is a
host-retained event time or null when older state has no reliable timestamp; it
is never invented from observation time. Filter `read=false|true|all` (default
false). Fingerprints and read receipts are exactly those used by web attention.

| Kind | Included condition | Requires action |
| --- | --- | --- |
| completion | Durable response-ready marker | No |
| question | Pending question or uncertain/rejected answer delivery | Required question or delivery recovery |
| approval | Pending approval | Yes |
| session-error | Retained session error | Yes |
| manual-unread | User's explicit unread marker | No |

V1 covers session facts, not host maintenance/provider/feedback notices or
`action:*` error receipts. Those retain existing web attention/discovery behavior;
an action error is not relabeled as an execution/session error. This policy avoids
duplicating a request error as an agent failure. It can be extended by new kinds
and typed targets in a future capability version. Transcript bodies, question
prompts, tool arguments, error details, paths and device-local views never enter
this summary surface.

Explicitly acknowledge only observed items via existing `attention.read`, always
supplying IDs and their exact fingerprints. A changed fingerprint is not marked
read; a disappeared ID can reject the request and requires refresh. Reading a
question or approval does not answer/approve it, and a read notice may still
represent unresolved work. Opening a view does not acknowledge anything.
Host-shared read receipts are distinct from each device's local record of which
notifications it has delivered.

Use the existing `/api/sessions/{id}/commands` for reply, stop and approval.
Capture the target ID before navigation and persist a stable command ID before
sending. Retry uncertain delivery with the same ID and arguments; never create a
new ID automatically. Mismatched URL/argument targets and changed payloads under the same command ID
are rejected. Observation/reconnection never submits or replays commands.

## Shared display receipts and identity

Every collection response includes the same `hostIdentity` and `hostInstanceId`
as attachment. A changed host is not an automatic retarget; a changed instance
requires rediscovery and a fresh complete traversal. Counts, sessions and attention
keep independent coherent revisions, not a fabricated cross-collection snapshot.

Discovery additionally advertises `identity:true` and
`dismissals:{version:1,action:"presentation.dismiss"}`. Every attention item and
active/preparing session carries its opaque exact-state dismissal descriptor.
Idle sessions have no activity dismissal. Active sessions may include a bounded
plain-text `display.summary` projected at the execution-event boundary. These
fields contain no raw tool arguments/results and require no historical transcript
hydration. See [shared presentation](presentation.md) for durable receipts,
revocation, stale-state handling and device-local preferences.

## Compatibility and cutover

The generic collections are the supported native-client path. The existing
restricted device credential now admits precisely these reads and shared display
receipts; it does not admit the full session collection or broader commands.
[Native pairing](native-pairing.md) owns approval and revocation.

`/api/companion` is removed. Its route, translation module and authorization
branch no longer exist. Native consumers use the generalized resources without
a fallback. Existing `companion-v1` credentials retain their restricted authority;
that historical scope name does not select an adapter. Unsupported discovery
leaves a service unavailable with an update message.

The rollout record must distinguish source qualification, service publication,
actual host adoption, client publication and actual device adoption. Browser
execution/device-v1 remains a separate enrollment and authority boundary.

When discovery advertises `observations.chatStatus: true`, request
`chatStatus=1` on either paginated collection to include the sidebar's current
`chatStatus: {kind, label}` for each session or notice target. Carry the option
through every continuation. The label is the bounded navigation status, without
question text, dependency targets or transcripts. Presentation dismissal and
unread receipts remain independent. A chat bubble can combine multiple visible
occurrences for the same host and session while retaining their individual
dismissal identities. The displayed count is the number of eligible chat bubbles.
