# Local app setup handoffs — v1

- **Status:** `RATIFIED` on `2026-12-22` (PR `#3254`; tracks `microsoft/amplifier-unified#3180`)
- **Baseline:** `c52cb4a` (`c52cb4a044af4c76434701f6db0a204ca3afc7a4`)
- **Clause prefix:** **LH** (Local Handoff)
- **Parent:** [Amplifier family vision](../docs/architecture/VISION.md), [Client experience (CX3, CX6, CX8)](client-experience.v1.md), [Host protocol (HP4, HP5, HP6)](host-protocol.v1.md), and [Component boundaries (CB1–CB6)](component-boundaries.v1.md)
- **Affected implementation lanes (`CB6`):** Amplifier host (`microsoft/amplifier-unified`), bundled web client (`microsoft/amplifier-client-web`), and any opted-in local target application implementing the target-owned import seam.
- **No `amplifier-core` change required.**

## Who builds against this

Amplifier host maintainers, bundled web/native client builders, local companion and assistant application authors (such as local MCP setup UIs, Vigil, Agent Instance, and Slack Connector), and security/acceptance reviewers.

## Problem & evidence motivating this contract

### Reported live observations and source-inspected behavior

- **Reported live in `microsoft/amplifier-unified#3180`:** When setting up local companion services (such as a local Slack connector, Agent Instance, Vigil, or local MCP setup sidecars) on a remote Amplifier host:
  1. **Unreachable loopback setup UIs (`U-4`):** Local setup pages bind to `127.0.0.1:<port>` on the host. A person accessing Amplifier from a remote laptop, tablet, or phone over LAN or Tailscale cannot open `http://127.0.0.1:<port>` without manual SSH port forwarding (`ssh -L ...`) or exposing the service over the LAN with self-signed TLS warnings.
  2. **Duplicate AI provider credential entry (`U-5`):** People who already configured AI provider accounts inside Amplifier still have to locate and re-paste static API keys separately for local companion apps, risking raw secrets in chat transcripts or shell history.
- **Source-inspected existing boundaries (`c52cb4a`):**
  - `amplifier_web/canvas_app_host.py:1-26`, `amplifier_web/canvas_app_host.js:6-23`, and `amplifier_web/server.py:663-675` implement Amplifier's trusted outer Canvas frame boundary (`frame-src`, `frame-ancestors 'self'`, `Permissions-Policy`) around an opaque sandboxed inner document that currently forbids forms and network access. `amplifier_web/external_canvas.py:50-70` resolves Amplifier's configured HTTPS or local loopback origin. Neither currently proxies a host-loopback setup UI into Canvas, and any loopback proxy is strictly a narrower, explicitly consented security relaxation compared to static Canvas documents.
  - `amplifier_web/setup.py:46-55, 63-107` defines provider environment mappings and masked configuration previews (excluding OAuth tokens). `amplifier_web/host/shared_runtime_config.py:1-6, 53-103, 106-126` selects shared model configuration, loads private key material, and prepares providers through the host runtime without intending to persist expanded credentials. `docs/SHARED-CONFIGURATION.md:35-36` explicitly promises that OAuth tokens are not copied to a second refresh owner, and `docs/SHARED-MODEL-ADAPTER.md:5-7` states that the shared model layer does not identify or configure downstream applications. Inspection of these files found no owner-consented credential handoff for independent local applications.
  - `amplifier_web/service.py:4436-4440` owns user-only approval admission and validates `expectedRequestHash` when supplied (these handoffs require mandatory request-hash binding, rejecting missing or stale hashes); `amplifier_web/auth.py:633-643, 690-692` enforces Amplifier's authenticated same-origin action gate; `amplifier_web/headless.py:224-227` shows that under Full access the host owns standing approval decisions (the headless terminal defers rather than prompting), so `LH1` and `LH5` consent must explicitly stay outside Full-access auto-approval.

---

## Scope & boundary overview

```text
U-4 (Local setup proxy in Canvas):
  Agent requests setup preview (registered/named loopback target: literal 127.0.0.1:<port> or [::1]:<port>)
    -> Amplifier shows once-only trusted owner consent via existing user-only approval owner
       (canonical host:port, listening process if observable, assistant-labeled purpose, TTL, Approve / Decline)
    -> Owner approves via authenticated same-origin action gate (never auto-approved by Full access)
    -> Amplifier opens ephemeral, origin-isolated Canvas setup frame with server-side per-session cookie jar
       and unguessable >=128-bit session path token (no Amplifier cookies/auth forwarded)
    -> Ends on End setup / owner closing setup view / TTL / upstream disconnect / host restart

U-5 (Consent-scoped AI provider handoff):
  Agent requests provider handoff (registered target ID only — never a filesystem path)
    -> Amplifier shows once-only trusted owner consent card (owner picks eligible static-key connection,
       discloses credential class, target identity, delivery mode, and revocation semantics)
    -> Owner approves via authenticated same-origin action gate (never auto-approved by Full access)
    -> Amplifier host delivers ONLY selected credential via target-owned seam (never through model,
       tool args/results, browser URLs, transcripts, logs, or argv)
    -> Returns non-sensitive receipt only ({requestId, state, providerLabel, target, deliveryMode})
```

Both `U-4` and `U-5` are strictly **same-host, once-only owner-consented** capabilities: `U-4` never proxies non-loopback network destinations (or Amplifier's own listeners) and `U-5` never exports credentials over the network or to model-visible surfaces.

---

## The promises

### Part A — Ephemeral host-proxied loopback setup UI in Canvas (`U-4`)

1. **LH1 — Once-only owner consent per loopback target (no silent SSRF or auto-approval).**
   An agent cannot open a loopback proxy session silently. Every request routes through Amplifier's existing user-only approval owner (`service.py:4436-4440`) and authenticated same-origin action gate (`auth.py:633-643, 690-692`) with **mandatory request-hash binding** (rejecting missing or stale hashes — stricter than optional hash checking on ordinary approvals), displaying the exact canonical loopback address and port, initial path (redacted if it carries query parameters), listening process name where the platform exposes it, and the service label and purpose explicitly marked **"provided by the assistant"**, plus the finite lifetime and **Open setup** / **Decline** controls. Consent is **once-only** and is never satisfied by Full access, reusable approval scopes, agent-dispatched actions, or dialog dismissal. Clients without Canvas report `unavailable` truthfully (`HP5`). When the originating client is observed as local (`microsoft/amplifier-unified#3247`), Amplifier may steer the person to open the local setup address directly rather than proxying.
   *Broken:* Full access auto-opens a loopback port, or an agent spoofs Amplifier's own UI to phish inside Canvas. *Affected:* all remote owners.

2. **LH2 — Strict loopback-only upstream, self-SSRF exclusion & redirect fence.**
   Approval binds immutably to one literal numeric loopback host (`127.0.0.1` or `[::1]` only — refusing `0.0.0.0`, `[::]`, other `127.x` addresses, IPv4-mapped forms, non-dotted encodings, DNS hostnames, non-loopback LAN/Tailscale/public IPs, link-local / cloud metadata addresses such as `169.254.169.254`, Unix sockets, and URLs with embedded userinfo `user:pass@`), one approved port, scheme (`http` or `https`), permitted setup routes/methods, owner, conversation, and expiry. Amplifier enforces the approved destination on every upstream connection independently of incoming browser headers, ignores ambient proxy environment variables, sends `Host` and `Origin` as the approved loopback authority, forwards only an explicit request-header allowlist, **refuses Amplifier's own listeners and privileged host control endpoints** (preventing loopback self-SSRF), disables automatic redirect following, and excludes WebSocket, SSE, and other streaming upgrades in v1. Same-target redirects are validated and rewritten to the session prefix; cross-port or external `https://` redirects are intercepted by Amplifier's trusted chrome (**"Continue at `<origin>`"**) rather than proxied or opened directly by the setup frame. If an upstream connection is refused or a listener identity change is detected, Amplifier terminates the session (`unavailable`); where listener identity cannot be verified continuously on a platform, the residual port-reuse window during the short session TTL is explicitly acknowledged.
   *Broken:* a proxied page pivots to Amplifier's own local API, another localhost port, or cloud metadata. *Affected:* host security boundary.

3. **LH3 — Hard origin, header, cookie & observation isolation from Amplifier.**
   A proxied setup UI must **never** run in Amplifier's authenticated origin, inherit browser/Amplifier cookies or auth, or alter Amplifier's origin policy. Amplifier renders the setup page inside a trusted host-owned outer frame whose CSP restricts `frame-src` strictly to that session's proxy prefix (preventing the inner frame from navigating elsewhere, per `canvas_app_host.py:1-5`) and displays a persistent **"Local setup page — not Amplifier"** chrome banner. Every proxied response (including error responses) sets **both** the response-header `Content-Security-Policy` sandbox (`sandbox allow-scripts allow-forms`, with `default-src`/`connect-src`/`form-action` restricted to `<session-prefix>`, permitting `style-src <session-prefix> 'unsafe-inline'`, `script-src <session-prefix> 'unsafe-inline'`, and `img-src <session-prefix> data:` inside the opaque sandbox so self-contained local setup pages render cleanly without weakening origin isolation, plus `object-src 'none'`, `base-uri 'none'`, `frame-ancestors 'self'`) and the matching iframe `sandbox="allow-scripts allow-forms"` attribute, plus `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, and `X-Content-Type-Options: nosniff`. Upstream response headers are filtered through a strict allowlist: `Set-Cookie` is **never** forwarded to the browser (consumed exclusively in an ephemeral, session-private server-side cookie jar destroyed on termination), and `Strict-Transport-Security`, `Clear-Site-Data`, `WWW-Authenticate`, `X-Frame-Options`, upstream CSP, and reporting headers are dropped. Amplifier strips incoming browser `Cookie`, `Authorization`, and `X-Amplifier-*` headers before forwarding upstream, sending upstream `Cookie` headers **only** from that session's private upstream cookie jar. Because the opaque frame sends `Origin: null` and cannot send Amplifier's `SameSite=Strict` cookies, the proxy route authenticates via an unguessable >=128-bit session path token (treated as a bearer credential, never placed in logs, receipts, app state, or agent-readable Canvas reads), supplies proxy-owned `Access-Control-Allow-Origin: null` / preflight handling for same-session `fetch()`/XHR, passes a forwarded-prefix header, and preserves the setup app's own CSRF checks without weakening Amplifier's origin gates. Unsupported web APIs (`document.cookie`, `localStorage`, `sessionStorage`, popups, downloads, service workers, and pages ignoring the forwarded prefix) fail closed cleanly rather than relaxing sandboxing. The ordinary Canvas App message bridge is **never** exposed to a proxied setup frame, and Amplifier blocks Canvas screenshots, previews, context capture, and agent-readable UI inspection of proxied setup frames.
   *Broken:* a compromised local setup page reads Amplifier cookies, calls `/api/actions`, or exposes user-entered secrets to the model via Canvas capture. *Affected:* owner session and credential confidentiality.

4. **LH4 — Ephemeral lifetime, truthful states & zero proxy-workflow leakage.**
   A loopback proxy session is bound to one conversation, one authenticated owner, and one approved loopback target, with a short bounded TTL (default 15 minutes, with an optional explicit one-click **Keep open** control in Amplifier's trusted chrome before expiry). Non-terminal states distinguish `pending_approval` and `active`; terminal states distinguish `ended` (owner clicks **End setup** or closes the setup view), `declined`, `expired`, `unavailable` (such as upstream connection refusal, listener change, or client without Canvas), and `unknown` (never claiming `completed`, since Amplifier never inspects upstream bodies). Termination (including host restart) immediately cancels in-flight upstream requests, destroys the session cookie jar, and returns `404`/`410` thereafter without ever auto-reopening on reconnect or restart. Transient viewer disconnects (such as a phone locking) preserve the active session until TTL (`HP4`, `CX6`); turn **Cancel** (`CX3`) cancels agent waiting without silently destroying an in-progress form unless the owner closes setup. Through the proxy and Canvas interfaces, proxied HTML, form inputs, query strings, cookies, upstream error bodies, and proxy path tokens never enter model prompts, tool arguments/results, chat transcripts, logs, telemetry, diagnostics, or durable state (an agent with separate host shell access or a separate desktop screen capture of the viewing device remains outside the proxy's own boundary); durable receipts record only `{requestId, state, targetPort, createdAt, endedAt}`.
   *Broken:* a proxy URL stays live after setup or host restart, or form secrets leak into chat history or logs. *Affected:* remote owners and privacy.

### Part B — Consent-scoped AI provider credential handoff (`U-5`)

5. **LH5 — Owner-driven selection, eligible credentials & zero handoff leakage.**
   An agent may request a provider handoff only by naming a **host- or owner-registered target application ID** (never a filesystem path) and an optional preferred provider family. Only the authenticated owner selects an eligible configured Amplifier AI connection (or declines) in a once-only trusted Amplifier consent card via the existing user-only approval owner (`service.py:4436-4440`) with **mandatory request-hash binding** and authenticated same-origin action gate (`auth.py:633-643, 690-692`) — never auto-approved by Full access, reusable scopes, or agent actions. Approval binds immutably to the selected connection, credential class, target ID, and delivery mode, is single-use and short-lived, and revalidates eligibility immediately before delivery. In v1, **only explicitly configured, exportable static API keys** are eligible for direct delivery: OAuth refresh/access tokens (such as ChatGPT OAuth) are **never** copied to a second refresh owner (`docs/SHARED-CONFIGURATION.md:35-36`) and instead display *"Not shareable; sign in directly inside `<target>`"*; GitHub Copilot tokens (which carry scope beyond inference, `setup.py:54`) are ineligible in v1; and ambient service-environment credentials are excluded by default unless explicitly opted in with provenance disclosure **and** independent qualification as an exportable static API key. Raw secrets never appear in model prompts, tool arguments/results, chat cards, browser URLs, logs, diagnostics, shell `argv`, or saved transcripts during the handoff workflow.
   *Broken:* an agent extracts a key via tool output, or Amplifier copies a rotating OAuth refresh token and breaks the owner's session. *Affected:* owner AI accounts and billing.

6. **LH6 — Host/owner-registered target-owned delivery seam (no arbitrary file writer; zero runtime coupling).**
   Amplifier delivers credentials as a **one-time static-key copy** strictly through **host- or owner-registered** target integrations (agents can never register targets or supply filesystem destinations) using a target-neutral seam that the target application owns (for example, a declared target import command reading the secret over private stdin, or a registered target adapter with a fixed, owner-verified private store — preserving `CB2`, `CB3`, and `docs/SHARED-MODEL-ADAPTER.md:5-7`). Initial v1 registered targets cover **Vigil** and **Agent Instance**. After delivery, the target owns its copied key independently with zero runtime coupling to Amplifier (the target keeps running when Amplifier is closed, upgraded, or restarted). When file storage is used by a registered adapter, every ancestor directory and target file is verified against symlinks and owner-only permissions (POSIX `0600` in v1, returning truthful `unavailable` on Windows until Windows ACL verification is implemented), updates are atomic preserving unrelated configuration, and replacing an existing target credential requires explicit disclosure on the consent card.
   *Broken:* an agent overwrites `~/.ssh/authorized_keys`, writes an API key into a workspace or synced folder, or couples an independent assistant's runtime availability to Amplifier. *Affected:* host integrity, secret safety, and service independence.

7. **LH7 — Truthful trust boundary, revocation & idempotent recovery.**
   The consent card clearly discloses the exact trust and revocation model before approval:
   - **Delivery vs. process isolation:** The handoff writes nothing beyond the selected credential and grants the target no access to Amplifier's other keys, chats, or settings via the handoff interface; however, filesystem permissions alone do not isolate mutually untrusted processes sharing the same OS user identity (or an agent holding host shell access). Stronger isolation requires a separate execution or credential boundary.
   - **Revocation truth:** Because v1 performs a one-time static-key copy with zero runtime coupling, the card discloses that the target holds an independent copy and authoritative revocation requires rotating or revoking the key at the provider (removing the target file does not invalidate a key already copied).
   - **Recovery (`HP6`):** Repeating the exact same `requestId` returns the saved receipt without re-delivering; a new handoff requires a new `requestId` and fresh owner consent. Failed or interrupted deliveries leave no temp or partial files after recovery, record an indeterminate post-commit interruption truthfully as `unknown`, and return only non-sensitive receipt fields `{requestId, state, providerLabel, target, deliveryMode}` with `state` in `granted`, `declined`, `failed`, `unavailable`, or `unknown`.
   *Broken:* the UI claims revoking in Amplifier invalidates an already-copied key, or a lost response replays delivery silently. *Affected:* security expectations and auditability.

---

## Non-goals & exclusions

- **Not a general reverse proxy or LAN tunnel:** `U-4` serves only short-lived, owner-approved, HTML/form/fetch local setup pages on literal `127.0.0.1` / `[::1]` (no WebSocket/SSE upgrades in v1, no non-loopback targets, no permanent hosting).
- **Not remote credential export or OAuth token cloning:** `U-5` never sends raw keys over the network and never clones OAuth refresh tokens to a second refresh owner.
- **Not a replacement for `U-3` (`microsoft/amplifier-unified#3179`):** External third-party web sign-in (Slack, Google, GitHub OAuth consent) stays in the person's top-level browser (never reverse-proxied through `U-4`). `U-4` also does **not** handle host-loopback OAuth return callbacks on a remote device (where redirecting a remote browser to `127.0.0.1` would hit the remote machine instead of the host).
- **No `amplifier-core` change:** Both capabilities live in the Amplifier host, bundled client, and opted-in target adapters.

---

## Acceptance (falsifiable checks)

- **LH1 / LH2 (Approval, Full-access fence & SSRF exclusion):** Requests without owner approval, under Full access without explicit click, or with stale/replayed/wrong-owner/wrong-conversation/changed-target approvals fail closed. Requests targeting DNS names, `0.0.0.0`, `127.0.0.2`, `169.254.169.254`, LAN/Tailscale IPs, `user:pass@`, Amplifier's own listening ports, WebSocket upgrades, or cross-port redirects are rejected. Upstream connection refusal immediately terminates the session.
- **LH3 (Isolation & compatibility across supported browsers):** Remote-browser tests across supported browser families exercise a stateful, CSRF-protected loopback setup fixture (inline `<style>`/`<script>`, `data:` images, form POST, same-session `fetch()`, relative and root-relative links, same-target redirect, external `https://` redirect intercepted by Amplifier chrome) and verify: upstream receives no **browser or Amplifier** `Cookie`/`Authorization`/`X-Amplifier-*` headers while stateful requests successfully receive only cookies from the session-private upstream jar; upstream `Set-Cookie` never reaches the browser; HSTS/Clear-Site-Data/upstream CSP are dropped; outer `frame-src` restricts navigation to `<session-prefix>`; both header and iframe `sandbox` are present; a malicious script inside the proxied page cannot read Amplifier cookies, call `/api/actions`, register a service worker, or access Amplifier DOM/storage; and Canvas screenshot/observation APIs refuse to capture the proxied setup frame.
- **LH4 (Lifecycle & zero leakage):** Clicking **End setup**, closing setup view, hitting TTL expiry, or restarting the host cancels in-flight requests, destroys the cookie jar, returns `404`/`410`, and never auto-reopens on reconnect; viewer disconnect without closing setup preserves the session until TTL; synthetic canary secrets submitted through the setup form and the >=128-bit proxy path token remain absent from model context, tool results, transcripts, logs, diagnostics, and SQLite.
- **LH5 / LH6 (Registered target & credential-class gating):** Owner-approved one-time static-key handoff through a registered target seam (Vigil and Agent Instance) succeeds on POSIX (`0600`) and returns truthful `unavailable` on Windows while synthetic canary key bytes stay absent from tool args/results, transcripts, logs, SQLite, and process `argv`. Unregistered target IDs, arbitrary path inputs, symlinked/group-writable ancestors, OAuth refresh-token connections (ChatGPT), and disabled/unrelated providers are refused; existing unrelated target configuration survives intact, and stopping Amplifier has zero effect on the target's operation.
- **LH7 (Decline, idempotent retry & uncertainty):** Declining writes nothing and returns `declined`; repeating the same `requestId` returns the saved receipt without re-writing; simulating failure before and after commit leaves zero temp/partial files and records truthful `failed`/`unknown` outcomes; a new `requestId` requires fresh owner consent.

---

## Ratification decisions (2026-12-22, PR #3254)

All four open design questions were resolved on `2026-12-22`:

1. **`U-5` delivery model:** **Pure Option A adopted** — one-time copy of static API keys from Amplifier's private key store (`keys.env`) or explicitly opted-in static environment variables into the target's own private store via a registered target-owned seam. **Zero runtime coupling** between Amplifier and independent Constellation agents (Option B broker and Option C shared-config coupling are explicitly rejected).
2. **`U-4` isolation & inline asset CSP:** **Adopted** — trusted outer Canvas frame (`frame-src` locked to `<session-prefix>`) + opaque sandboxed inner setup frame (`sandbox="allow-scripts allow-forms"` paired with identical response-header CSP sandbox, unguessable >=128-bit path token, proxy-owned CORS/preflight, ephemeral per-session server-side cookie jar), permitting `style-src <session-prefix> 'unsafe-inline'`, `script-src <session-prefix> 'unsafe-inline'`, and `img-src <session-prefix> data:` inside the opaque sandbox so self-contained local setup wizards work cleanly.
3. **Host-loopback OAuth return callbacks & consumer UX verification:** **Confirmed** — `U-4` stays focused on proxying local `/setup` pages (not rewriting host-loopback OAuth callback URLs); during implementation, verify the live end-to-end click-through experience to minimize user clicks and instructions.
4. **Initial `U-5` registered targets & platform scope:** **Vigil + Agent Instance first, POSIX-first (`0600`)** with truthful `unavailable` on Windows until Windows ACL verification is implemented.

---

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-21 | Initial draft candidate contract (`LH1–LH7`) for `U-4` and `U-5` pinned to `c52cb4a`. | Grounded in `microsoft/amplifier-unified#3180`, `amplifier_web/canvas_app_host.py:1-26`, `amplifier_web/canvas_app_host.js:6-23`, `amplifier_web/server.py:663-675`, `amplifier_web/external_canvas.py:50-70`, `amplifier_web/setup.py:46-55, 63-107`, `amplifier_web/host/shared_runtime_config.py:1-6, 53-103, 106-126`, `amplifier_web/service.py:4436-4440`, `amplifier_web/auth.py:633-643, 690-692`, `amplifier_web/headless.py:224-227`, `docs/SHARED-CONFIGURATION.md:35-36`, and `docs/SHARED-MODEL-ADAPTER.md:5-7`. |
| 2026-12-21 | Incorporated Astra 6.3 and Fable 5.2 review findings. | Independent Astra 6.3 and Fable 5.2 reviews against `c52cb4a`, `CX3/CX6/CX8`, `HP4/HP5/HP6`, and `CB1–CB6`. |
| 2026-12-22 | **Ratified** and promoted to `contracts/local-app-setup-handoff.v1.md` (PR `#3254`): Pure Option A one-time static-key copy with zero runtime coupling, inline `<style>`/`<script>` and `data:` images inside opaque sandbox, focused on `/setup` pages with click-through UX verification, Vigil + Agent Instance targets first, POSIX-first (`0600`) with truthful `unavailable` on Windows. | Owner ratification on `microsoft/amplifier-unified#3254`. |
