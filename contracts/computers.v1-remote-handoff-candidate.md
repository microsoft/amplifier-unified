# Computers — v1 amendment candidate: remote-client device resolution and interactive browser handoff (U-2 / U-3)

- **Status:** `DRAFT — CANDIDATE FOR REVIEW` (proposed for `microsoft/amplifier-unified#3179`; **not yet ratified**, `contracts/computers.v1.md` is unmodified in this PR)
- **Target locked contract:** [Computers — v1](computers.v1.md) (baseline pinned at commit `c52cb4a`, `c52cb4a044af4c76434701f6db0a204ca3afc7a4`)
- **Parent:** [Amplifier family vision](../docs/architecture/VISION.md), [Client experience (CX3, CX8)](client-experience.v1.md), and [Component boundaries (CB1–CB6)](component-boundaries.v1.md)
- **Related landed prerequisite:** `microsoft/amplifier-unified#3247` (`c52cb4a`) — ephemeral, in-memory `locality` (`"local"` | `"remote"`) and `platform` hints on `/inputOrigin` (`U-1` Phase 1)
- **No `amplifier-core` change required.**

## Problem & evidence motivating this amendment

### Reported live observations and source-inspected behavior

- **Reported live in `microsoft/amplifier-unified#3179`:** During personal assistant onboarding from a remote macOS browser connected to a headless Linux Amplifier host, computer operations targeted the headless host (which lacked signed-in browser sessions for external accounts), forcing manual SSH tunneling to reach the laptop's computer-control helper (`v0.6.9` on the laptop at the time of the report).
- **Source-inspected silent host-default & default-persistence (`U-2`):**
  1. `amplifier_web/computers.py:404-416` (`Computers.selected`) resolves an omitted `deviceId` (with no saved conversation selection) to the sole ready row marked `reachLocal is True` — which includes both a host-local personal browser and the host-owned managed separate browser (`computers.py:1272-1280`) — regardless of the originating client's observed locality (`c52cb4a`).
  2. `amplifier_web/computers.py:1549, 1652, 1717` persist the default-resolved `deviceId` into `computerSelections[sid]` on target selection/calls, so a conversation started locally on the host and later continued from a remote laptop remains pinned to the host even when the user never explicitly selected a computer.
- **Source-inspected absence of interactive login/consent handoff (`U-3`):**
  - `amplifier_web/computers.py:1585-1605, 1622-1623` implements private setup management through authenticated local CLI opening or `caller.handoff` (explicitly refused to agents because setup handoffs carry setup credentials), not a public interactive sign-in/OAuth handoff for ordinary user destinations.
- **Source-inspected component & transport boundaries:**
  - `components/reach.source.json` pins the current default selected computer-control component (`bkrabach/amplifier-smart-tool-reach` `0.6.10`, `e311e1f681901e0f69a6d1a7213e5358d90e1d24`). The manifest establishes default delivery selection, not runtime qualification of a new handoff method; adding `U-3` requires a corresponding public advertised capability on the selected component and truthful absent-capability behavior when an older or substituted component lacks it (`CB1`, `CB3`, `CB4`).
  - `amplifier_web/client_views.py:116-165` (`c52cb4a`) records ephemeral client `locality` and `platform` strictly as an **informational hint**, never as proof of physical presence or authorization. A local port forward using a `localhost` `Host` (such as `ssh -L`) cannot be told apart from a local browser, while a same-machine browser using a LAN or Tailscale hostname safely reports `"remote"`.

---

## Proposed exact diffs against `contracts/computers.v1.md` at `c52cb4a`

### Change 1 — `## One execution owner` (second paragraph): locality-safe computer resolution (`U-2`)

#### Current text

```markdown
Unified owns the conversation's selected computer, compact activity presentation,
optional preview and the connection to its existing tool system. A computer selected
in one conversation does not retarget another. Selection is a preference, not proof
that a device is ready or an input effect occurred. Changing it never silently
redirects already accepted work. Unavailable targets remain identified and recoverable.
```

#### Replacement text

```markdown
Unified owns the conversation's selected computer, compact activity presentation,
optional preview and the connection to its existing tool system. A computer selected
in one conversation does not retarget another. Selection is a preference, not proof
that a device is ready or an input effect occurred. Changing it never silently
redirects already accepted work. Unavailable targets remain identified and recoverable.

When an operation omits a computer identifier, Amplifier resolves the computer
against the originating authenticated client of the accepted work (never whichever
client most recently viewed the conversation) using one uniform definition of
**a computer on the Amplifier host** (the person's computer there, the separate
browser, or **Amplifier's own computer**):

- An explicit computer identifier takes precedence over an explicit saved
  conversation selection. Neither overrides the selected component's current
  identity, grant, readiness or access-mode checks. A selected but unavailable
  computer remains identified and recoverable; Amplifier never silently substitutes
  another computer. A computer chosen only by default resolution is not saved as
  an explicit conversation selection.
- With neither explicit identifier nor saved conversation selection, Amplifier may
  use an explicit owner-established association in Amplifier between the originating
  authenticated client and an already-linked computer identified by the selected
  component's verified identity. That association is scoped to that owner and
  client, is distinct from an ordinary conversation-scoped composer pick, is never
  inferred from hostnames, platforms, IP addresses or transport metadata, and ends
  once the selected component reports that connection unlinked, revoked or replaced
  (re-linking does not restore it).
- Without such an association, only an originating client observed as local may
  default to the sole ready computer on the Amplifier host. A remote, unknown,
  stale, disconnected, peer-originated or conflicting origin requires explicit
  selection: Amplifier refuses without silently targeting a computer on the Amplifier
  host and lists only ready computers the caller is authorized to discover with
  plain labels (or guides **Link computer** when none are linked). Host-owned
  targets on the Amplifier host remain explicitly selectable by identifier whenever
  a task intends host-side execution.
- Observed client locality is a routing hint, never proof of physical presence or
  authorization. Neither locality hints, client-to-computer associations, generic
  device enrollment, native chat-client pairing nor linked Amplifier instances ever
  create a computer-control grant, copy credentials or elevate `browser-only`
  access to full-computer control.
```

---

### Change 2 — `## Work, interruption and recovery` (append interactive browser handoff boundary, `U-3`)

#### Current text

```markdown
Browser content is data, not authority. Model-specific tool results, image geometry,
action order and requested confirmation signals survive the adapter. An actual
required decision is asked concretely in the conversation; there is no additional
Unified approval ritual for ordinary authorized computer work. Browser-only and full
computer access follow the access mode selected in that component through every
fallback.
```

#### Replacement text

```markdown
Browser content is data, not authority. Model-specific tool results, image geometry,
action order and requested confirmation signals survive the adapter. An actual
required decision is asked concretely in the conversation; there is no additional
Unified approval ritual for ordinary authorized computer work. Browser-only and full
computer access follow the access mode selected in that component through every
fallback.

When a task on a ready interactive computer reaches a sign-in, consent or OAuth
step requiring the person's direct browser action, Amplifier may invoke a public
interactive browser handoff on the selected computer-control component (distinct
from the private setup handoff in **Setup and settings**):

- **Single execution owner & capability discovery:** Interactive browser handoff
  is available only when advertised by the selected component through its public
  interface. The selected component owns opening or focusing a top-level browser
  tab on the target device, enforcing destination policy, site restrictions and
  access mode, and observing an expected, request-bound return destination. Amplifier
  owns only the conversation-scoped request (at most one active handoff per
  conversation), one compact trusted chat card (**Continue in browser**, **Done**,
  **Cancel**), durable receipt and safe resumption. A headless target (such as a
  separate headless browser) or a component that does not advertise interactive
  handoff returns a truthful `unavailable` result without opening a browser,
  exposing sensitive URLs, widening access or falling back to an alternate
  controller; ordinary authorized computer operations remain independently usable.
- **Trusted presentation & destination policy:** The handoff card displays the
  destination origin derived by the host from the URL (rendering internationalized
  domain names in punycode), the target computer's display name, and the purpose
  explicitly labeled as assistant-supplied text. The destination opens in a
  top-level browser context only when the authorized person activates **Continue in
  browser** (never unprompted and never inside an embedded third-party frame).
  The selected component validates the initial destination and any automatic
  return destination against its policy and site restrictions (allowing normal
  person-driven federated sign-in redirects subject to standing site restrictions);
  a disallowed or unexpected automatic-continuation destination stops automatic
  continuation and requires a new informed decision. Browser content cannot
  authorize a destination, retarget the handoff or mark it complete. Loopback
  destinations (including `http://`, `https://`, equivalent loopback addresses and
  redirects) are permitted only when the selected component establishes that the
  destination service and target browser share the intended local network context;
  remote computers and isolated guest private computers reject host-loopback
  destinations. URLs with embedded userinfo (`user:pass@`) are always rejected.
- **Credential & observation confidentiality:** Authentication secrets,
  authorization codes, OAuth state, PKCE verifiers, callback parameters, session
  identifiers, bearer tokens and setup credentials remain within the legitimate
  browser and authentication owner; Amplifier and the agent never place them in
  model-visible arguments, handoff payloads, cards, transcripts, previews, logs or
  durable receipts. Where an authentication protocol requires sensitive navigation
  parameters, its legitimate owner constructs and consumes them outside the
  model-visible handoff interface. From handoff start until a terminal state, the
  selected component blocks screenshots, previews and page reads of the handoff
  tab from reaching the model or transcript, and neither Amplifier nor the agent
  auto-clicks sign-in or consent controls. Handoff results and durable receipts
  carry only the request identity, non-sensitive outcome and destination origin —
  never path, query, fragment or raw callback URLs; the trusted chat card displays
  only that host-derived origin, the target computer name, the assistant-labeled
  purpose and the handoff controls, never sensitive URL components.
- **Finite, interruptible, non-replaying lifecycle:** Each handoff carries a unique
  request identity bound to the conversation, authorized principal, verified
  computer and target, with a bounded lifetime and explicit terminal states:
  `completed` (authorized human **Done** or component-validated request-bound
  return destination), `cancelled` (card **Cancel**, **Interrupt**, or the person
  closing a handoff-opened tab), `expired`, `unavailable` and `unknown`.
  `completed` means the handoff finished, not proof that sign-in succeeded; the
  ensuing task must verify its application result separately. Card **Cancel**
  declines only that handoff; **Interrupt** cancels the active work through an
  independent cancellation path without requiring Resume, and neither closes a
  person's pre-existing tab. Cancellation does not undo completed effects or prove
  an in-flight effect did not occur; an uncertain dispatched navigation, transport
  loss or host restart is recorded as `unknown` and is never automatically reopened
  or replayed on reconnect, restart, expiry or duplicate/late notification. A fresh
  attempt requires renewed target validation, state observation and a new request
  identity.
```

---

### Change 3 — `## Acceptance` (append six acceptance items)

#### Current text

```markdown
- Linking a remote headless peer still refuses control until explicit operator
  approval is recorded; local private-computer provisioning never relaxes
  peer-linking or physical-desktop grants.
```

#### Replacement text

```markdown
- Linking a remote headless peer still refuses control until explicit operator
  approval is recorded; local private-computer provisioning never relaxes
  peer-linking or physical-desktop grants.
- When neither an explicit identifier nor an explicit saved conversation selection
  exists and the originating authenticated client has remote, unknown, stale,
  disconnected, peer-originated or conflicting locality (including after restart,
  across two clients sharing one conversation, or after a local-then-remote switch
  where the prior computer was chosen only by default), omitting a computer
  identifier never silently targets a computer on the Amplifier host; Amplifier
  resolves only an explicit owner-bound association or returns a structured
  selection refusal listing only caller-authorized ready computers, while explicit
  identifier selection of host-owned targets (separate browser or **Amplifier's
  own computer**) continues to work and an explicitly selected unavailable
  computer is never silently replaced.
- Matching hostnames, OS platforms, IP addresses, generic device enrollments,
  native chat pairings or linked Amplifier instances never implicitly associate a
  client with a computer or grant control; once the selected component reports a
  linked computer unlinked, revoked or replaced, any prior client association ends
  and resolution fails truthfully without falling back to a computer on the
  Amplifier host.
- An interactive browser handoff on a ready remote computer displays the
  host-derived punycode origin, target computer name and assistant-labeled purpose
  in trusted UI, opens a top-level tab only after the authorized person selects
  **Continue in browser**, rejects host-loopback destinations and redirects (both
  remote and isolated-guest browsers) and userinfo URLs, halts automatic
  continuation on unexpected destinations, respects `browser-only` access and site
  denylists, and blocks screenshots, previews and page reads of the handoff tab
  until a terminal state.
- Sensitive authentication material (authorization codes, state, PKCE verifiers,
  callback parameters, cookies, bearer tokens, setup credentials, paths, queries
  and fragments) never appears in model-visible handoff arguments, observations,
  results, cards, transcripts or durable receipts; human **Done** without completed
  sign-in does not forge authenticated state, and duplicate or stale completion
  events never start new work.
- Card **Cancel** declines only the handoff while **Interrupt** stops active work
  without requiring Resume and without closing pre-existing tabs; cancellation
  during dispatched navigation, transport loss or host restart records an `unknown`
  receipt and never automatically reopens the URL or replays the handoff on
  reconnect.
- Checked against both an unsupported fixture peer and a compatible released
  component: a headless target or a component lacking advertised interactive
  handoff returns a truthful `unavailable` refusal without opening a browser,
  exposing sensitive URLs, widening access or falling back to an alternate
  controller, while ordinary authorized computer operations remain usable.
```

---

## What remains unchanged in `contracts/computers.v1.md`

- **One execution owner (`CB3`):** The selected computer-control component remains the sole owner of device enrollment, linking grants, browser drivers/extensions, denylists, and tab execution.
- **Non-translation boundaries:** Generic device enrollment, native chat-client pairing, and linked Amplifier instances never translate into computer-control grants, copy credentials, or grant reverse control.
- **Access-mode enforcement:** `browser-only` access can never escalate to desktop, file, or program control through device resolution or interactive handoff.
- **View-only fallback & legacy retirement:** **Share screen** remains view-only and retired built-in controllers stay absent.

---

## Design trade-offs & open questions for review (before implementation)

1. **Where should the optional owner-bound `originating client -> linked computer` association live?**
   - **Option A (Recommended — minimal Amplifier UI preference):** Store only the already-linked computer's opaque verified identifier on the client record in Amplifier, created strictly by an explicit owner action (e.g., *"Use this computer as default for this browser"* in **Settings → Computers**), distinct from an ordinary conversation-scoped composer pick. Zero new pairing protocol; invalidated automatically when the component reports that computer revoked/replaced.
   - **Option B:** Expose a verified client-side peer fingerprint through the computer-control component's **Link computer** flow. Reduces one setup click on first remote use, at the cost of coupling Amplifier to a new pairing field.
2. **Default behavior for host-initiated / scheduled work with no browser client (`clientId: null`):**
   - **As drafted, Change 1 encodes Option B:** work with no originating client (for example a scheduled run) is refused without an explicit computer. Adopting Option A adds this sentence to the third bullet of Change 1: *"Work with no originating client (such as a scheduled run) may use the same default only when it was created from a client observed as local."*
   - **Option A (Recommended):** Keep today's sole-ready-host-local default **only** for host-initiated/scheduled runs created from a client observed as local, while treating unknown/post-restart browser origins and peer-originated work as requiring explicit selection.
   - **Option B (Strictest — currently encoded in Change 1):** Require an explicit `deviceId` for *all* non-local inputs, including scheduled/host-initiated runs (simplest single rule; scheduled tasks using a local separate browser must record their `deviceId` at creation time).
3. **Completion signal for interactive browser handoff (`U-3`):**
   - **Option A (Recommended — human Done + optional component-bound return destination):** Support explicit human **Done** on the handoff card plus an optional request-bound expected return destination validated inside the selected component (returning only `{requestId, state: "completed", origin}` — never path, query, or fragment).
   - **Option B (Human Done only):** Minimal public component method (open/focus top-level tab + isolate observations + track tab close), at the cost of 1 extra click ("Done") even when sign-in finishes cleanly.
4. **Lightweight baseline when a remote browser has no linked computer at all:**
   - When a remote user has **not** linked their laptop to the computer-control component, a plain trusted chat card opening an `https://` link in the user's current browser tab + **Done** needs no component at all (useful for standalone web consent flows where the agent doesn't need to keep driving that browser afterward). Should Amplifier ship that component-free link-card baseline alongside `U-3`, or keep interactive browser handoffs exclusively on the `computers` surface?
5. **U-3 scope vs. host-CLI OAuth flows & host-local loopback setup UIs (`127.0.0.1`):**
   - As drafted, `U-3` covers **web sign-in and consent authenticating the browser session on the target computer** (e.g., signing in to Slack/GitHub/Google in the browser so subsequent authorized browser work can proceed). It intentionally excludes two host-CLI flows: (a) host-CLI authorize URLs that embed OAuth `state`/PKCE parameters in model-visible arguments (confirm whether `U-3` should strictly reject URLs carrying those parameters), and (b) host-local `127.0.0.1:<port>` setup UIs and loopback OAuth callback redirects on remote devices, which belong separately to **`U-4`** (`#3180`, host-proxied Canvas frame).

---

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-21 | Initial draft candidate amendment for `U-2` and `U-3` pinned to `contracts/computers.v1.md` at `c52cb4a`. | Grounded in `microsoft/amplifier-unified#3179`, landed `U-1` PR `#3247` (`c52cb4a`), `amplifier_web/computers.py:404-416,1272-1280,1585-1605,1622-1623,1652`, `amplifier_web/client_views.py:116-165`, `components/reach.source.json` (`0.6.10` / `e311e1f`), and `contracts/computers.v1-candidate.md` (`#3164`). |
| 2026-12-21 | Incorporated Astra 6.3 and Fable 5.2 review findings: removed internal names (`reachLocal`, `/inputOrigin`, `computers.manage`, error codes) from normative text; unified the host-computer definition; prevented default-resolved targets from persisting as explicit conversation selections; disallowed silent host default on unknown/stale/peer origins; strengthened U-3 destination/punycode disclosure, user-initiated top-level tab opening, loopback network-context isolation (including guest VMs and redirects), observation isolation and origin-only receipts, cancellation uncertainty, and `CB1` absent-capability behavior. | Independent Astra 6.3 and Fable 5.2 reviews against `contracts/computers.v1.md` (`c52cb4a`), `contracts/component-boundaries.v1.md` (`CB1–CB6`), and `contracts/device-connections.v1.md`. |
