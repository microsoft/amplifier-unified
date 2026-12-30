# Context inspector: retained host requests

The bundled web client's **Chat overview → Context inspector** opens a native
Canvas tab, not a modal or embedded page. It is a passive view of a bounded
native-adapter observation, not a prompt editor.

The existing Canvas owns resizing, full-window focus, hide/reopen, document tabs
and dirty-view protection. Opening the inspector does not change the selected
chat or replace other saved documents. Only the live-view identity is saved as
an artifact; captured text remains in its existing private bounded store.
Container width, not device width, chooses a single column below 680px, a
master/detail split at intermediate widths, and a bounded navigation column with
an expanding reader above 1100px. Resizing keeps the selected request, category,
item and view mounted, with no additional inspection reads.

## Layout and views

The inspector separates **Explorer** and **Limits & diagnostics** into two
distinct views via a segmented switch in the top header (never rendered as a
cramped split):

- **Top summary** (elevated above the Explorer): request selector, view switch,
  manual Refresh, shell-owned Details toggle, primary provider-reported input
  token counter, capacity progress bar (showing cached input, uncached input,
  output reserve, and remaining or over-window balance), compact stat pills
  (cache hit rate, output/thinking tokens, prompt cost estimate when available,
  input delta vs. previous retained request, and compaction status), and an
  interactive category composition bar + legend across all 6 categories.
- **Explorer view**: master/detail browser over 6 categories (**Instructions &
  files**, **Tool definitions**, **Conversation & results**, **Thinking &
  media**, **Compacted summary**, **Reminders**). Supports largest-first or
  prompt-order sorting, search across item labels/sources/tool names,
  redacted/unsized filters, and a top-consumers shortlist on the category root.
  Item readers auto-detect and safely render Markdown, JSON, tool envelopes,
  tool definitions, XML reminders, and plain text, with icon-only **Copy** and
  **Raw source** toggles. Below 680px, selecting an item condenses the summary
  into one expandable row (`<= 49px`) while keeping Refresh/selector focus
  stable when clearing selection.
- **Limits & diagnostics view**: dedicated full-pane breakdown of model window,
  input allowance, output reserve, provider preflight count/fit receipts,
  limit evidence (compact `reasonCode`s, grouping identical missing causes
  without dropping field names), maintenance status, retention boundary, and
  omission statistics when capture bounds are reached.

Known exact model windows have a labeled reported-input/output-reserve
comparison; it is not a provider-wire count or fit guarantee. Unknown windows
use a distinct unknown-denominator summary (and render an input-allowance bar
only when a verified input allowance is captured), never an invented window
percentage. If reported input plus the captured reserve exceeds the known model
window, the comparison names the excess in text and its accessible description
rather than reporting zero remaining. Busy passive refresh retains keyboard
focus on the request controls and suppresses duplicate requests.

## Current maintenance metadata

The authenticated host action `context.maintenance.status` accepts only a
`sessionId`. It reads the already mounted context manager's finite in-memory
maintenance observation: last admission, active attempt and last completed
attempt, including phase, count/model call totals and safe failure classification.
The existing `/api/actions` endpoint carries this read for authenticated clients.
Agents can inspect only their calling conversation; authenticated user clients
can select another registered conversation through the ordinary action API.

This is separate from `context.inspect`, which reads retained foreground request
observations, and from `task.get` / `runtime.control(task.get)`, which
deliberately keep their cold saved-state behavior. It does not require
body-recording consent: no messages, summaries, provider payloads, exception
text, credentials or file contents are returned. The host and worker both
project a fixed field/value allowlist. The inspection never starts, resumes or
restarts a worker, enters a model turn, acquires a writer, schedules
maintenance, counts tokens, or clears Stop. It bypasses the worker's execution
lock, so it can observe an active count without waiting for that count or a
tool to complete.

An inactive/loading/retiring worker returns `unavailable`; an unresponsive
worker returns `inspection_timeout` after five seconds without cancelling its
work or retaining an inspection busy fence. A worker or session change
invalidates the observation. Older context modules and attempts without
metadata report `unsupported` or `not_reported`. Neither means maintenance
never ran. The observation is a snapshot, not a new maintenance request or a
durable audit log. `checkpointSaved` records the module's persistence callback
outcome, while `checkpointPublished` records its in-memory publication; neither
alone establishes that a new summary reduced the next provider request.
Restored checkpoints, foreground omission and newly completed compaction remain
distinct evidence.

## Meaning and limits of retained requests

- Default selection is the latest-started **completed foreground call retained
  by this adapter**. A newer retained running/failed attempt is separate. Each
  view binds a session, call ID, start time, provider and model. Background
  calls and child calls cannot replace the root's observation. Missing/expired
  observations are not reconstructed from saved history, current files or drafts.
- The observation boundary is the **host-final ChatRequest**, inside the
  existing fitted/revalidated provider wrapper and after call admission. It is
  not the provider's final wire serialization or hidden server state. No Core or
  provider protocol is required to depend on Unified.
- Provider-reported input usage and an existing provider-count receipt are
  separate from the local text heuristic: `ceil(Unicode code points / 4)` per
  known text span. Category/item shares use the known/measured text estimate,
  never the provider total. Redacted spans preserve a size heuristic derived
  only from the sanitized copy (`sanitized_heuristic`). Thinking and image
  blocks are recorded as metadata-only items (`unsized`); provider wire framing
  and opaque server state remain outside the local text sum rather than being
  rendered as a fake arithmetic remainder. Cached input still occupies context.
- Context-file wrappers (`<context_file paths="...">`) skip whitespace-only
  separators so empty `System 1` fragments do not clutter instructions.
  `<system-reminder source="...">` tags inside ephemeral reminder messages
  (`metadata.ephemeral`) are split into named items in the **Reminders**
  category. Tool definitions are extracted into **Tool definitions** (with
  compact bounded JSON schemas), and assistant tool calls are deduplicated
  across `ToolCallBlock` and `message.tool_calls` with structural redaction
  before serialization.
- Model window, request input allowance, and output reserve are independent. A
  window is shown only from an exact budget decision (`context_window_tokens`)
  or provider default metadata matching this exact model. If provider default
  metadata contradicts a larger captured `requestInputAllowance` (for example,
  a 200k default paired with a 1M active input allowance), the contradictory
  default is rejected (`contradictory_provider_default`) rather than displayed
  as the model window or replaced by the allowance. `input_limit_independent_of_output`
  is preserved from allowlisted budget metadata when present.
- Legacy `configuredContextBudget` and `compactionThreshold` fields are omitted
  when unset instead of displaying permanent `Unknown` rows.

### Passive final-fit budget attribution

`SurfaceProvider` prepares media through `host.media.prepare_media` after
ordinary surface delivery preparation and retains a private `FitTicket` sharing
its exact immutable fitted request serialization, budget attempt, and
normalized options (weakly referencing the original request and execution task).
`ExecutionEvents` claims the ticket synchronously before metadata/admission
awaits and consumes it once at final synchronous admission after verifying the
current encoding and options still match.

Image validation is **execution evidence, not optional diagnostic evidence**: it
runs synchronously after metadata/admission and before provider entry, including
when Work, the inspector, or a numeric ticket is absent. Refusal records the
admitted call's error and never silently retries or substitutes pixels.

Budget attribution flows exclusively through the fitted-owner `FitTicket` path
(no legacy fingerprint candidate pool or parallel capture-stage trace state).
Paths without a fitted owner, unsupported options, or mutated requests suppress
numeric attribution honestly without affecting execution, quota admission,
refitting, or retries.

## Privacy and bounded retention

With ordinary recording off, the adapter retains only an explicit content-free
allowlist of item fields (index, category, generic role/block kind, size
estimate, and safe metadata) — **never text, source paths, content hashes, tool
names, or tool call arguments**. Recognizable secrets are redacted using the
shared `provider_recording` redactor (fail-closed if redaction fails). An
explicit mounted provider `raw:false`/`raw_debug:false`, or disabled diagnostic
capture, suppresses composition observation.

Sanitized verbatim copies require the existing provider-request recording
preference and the mounted provider's explicit recording opt-in. Text hashes
bind the captured redacted copy, not a later disk file. Current recording
revocation gates content reads and is rechecked after asynchronous file work.

Projection redaction and hashing run off the event loop in the store's
background write thread (`snapshot_request` synchronously captures a bounded
in-memory copy; `finalize_projection` redacts, hashes, and persists).

Bounded storage limits:

- **Ring size:** 4 most recent retained requests per session, readable for up to
  30 days (or the shorter diagnostic retention preference). Expired indexed
  files are physically removed on the next capture or by session deletion.
- **Projection bounds:** up to **2,048 items**, **4,000,000 scanned characters**,
  **8,192 visits**, and **120,000 characters (480,000 UTF-8 bytes) per item**.
  Tool definitions (up to 512), prefix instructions/summaries (1,024-visit head
  reserve), and the newest conversation tail (walked newest-first with remaining
  visits) receive dedicated traversal and selection priority. When bounds are
  hit, `omittedStats` reports omitted item counts and estimated characters/tokens
  with `complete: false` whenever visit exhaustion or unmeasurable spans prevent
  exact totals. Oversized items are recorded metadata-only (preserving full
  estimated size without storing a body excerpt).
- **Disk & page caps:** `index.json` (`<= 64 KB`), per-request digest-keyed
  `<sha256>.json` manifests (`<= 2 MB`, enforced with batched
  oldest-conversation-first compaction and span rebuild so dropped items are not
  written to disk), and `<sha256>.txt` body files (`<= 16 MB`).
  Selected item reads use **120,000-character pages** so all normal captured
  items load completely in a single read without dead pagination.

## Read interface and ownership

`context.inspect` accepts `sessionId`, optional `callId`, optional `itemId`, and
a Unicode `offset`. An item read must name its exact call. Agent reads are
caller-scoped; authenticated UI reads follow ordinary session identity/access.
No browser argument chooses a path.

Canonical implementation owners:

- `execution_events.py` / `runtime_worker.py`: admission identity and optional
  native observation installation; `surface_delivery.py` remains the fitting
  owner.
- `provider_capture.py`: `FitTicket`, `claim`/`consume`, provider wrapper
  identity chain, and bounded option normalization.
- `context_inspection*.py`: bounded projection, background redaction/storage,
  diagnostic ring, and authorized reads; never an execution context or recovery
  source.
- `context-inspector.jsx` / `context-inspector-format.jsx`: elevated visual
  summary, separate Explorer vs. Limits & diagnostics views, safe formatted
  reader with Copy/Raw toggles, and late-response fencing.

## Focused checks

- `tests/test_context_inspection.py`, `tests/test_context_inspection_redesign.py`,
  `tests/test_context_inspection_binding.py`, `tests/test_provider_capture.py`,
  `tests/test_provider_capture_production.py`, `tests/test_request_projection.py`
  cover Core/Foundation final-request and streaming boundaries, 6-category
  projection, separator/reminder/tool-call handling, redaction and recording-off
  privacy allowlists, background finalization, contradictory default rejection,
  and bounded storage.
- `tests/web/context-inspector-browser.mjs` and
  `tests/web/context-inspector-layout-browser.mjs` (desktop + `CONTEXT_LAYOUT_MOBILE=1`)
  run against the pinned built client bundle and live fixture server, verifying
  separate Explorer vs. Diagnostics views, elevated composition bar, formatted
  reader + Copy/Raw toggles, single-read bodies, narrow 320/390px reading
  geometry (`<= 49px` bar, `>= 340px` visible text, zero horizontal overflow),
  focus retention during refresh, and light/dark themes.
