# Execution environments — v1 (DRAFT)

- **Status:** `DRAFT` (DRAFT scope ratified `2026-12-18`; **not** `FROZEN` — awaiting [Converge §5 Freeze Bar](#conformance-and-freeze-bar) satisfaction before `FROZEN` promotion)
- **Clause prefix:** **EE**
- **Owner:** `amplifier-unified`
- **Parent:** [Unified family vision](../docs/architecture/VISION.md)
- **Subordinate to:** [Component boundaries](component-boundaries.v1.md), [Client experience (CX8)](client-experience.v1.md), and [Computers](computers.v1.md)
- **Provenance:** Published from the initial v1 candidate proposal upon intent-steward DRAFT scope ratification on `2026-12-18`; detailed implementation provenance and receipts live in the [non-normative evidence record](../docs/architecture/evidence/execution-environments.v1.md).

DRAFT scope obligations only (not yet `FROZEN`); no `amplifier-core` change is required.

## Motivation

Consumer installations need isolated local execution and honest post-build verification out of the box, without requiring separately installed developer toolchains, exposing the person's desktop or credentials, or mislabeling shared-kernel containers or host-local browsers as VM-isolated. Without one canonical contract governing execution classes, automatic non-expanding placement, fail-closed network and credential boundaries, durable lifecycle ownership, and explicit verification receipts, separate components drift in isolation claims, fall back silently across security boundaries, or conflate build completion with verified interactive behavior. For measured baselines, source references, merged receipts, and current qualification gaps (explicitly non-normative), see the [execution environments evidence record](../docs/architecture/evidence/execution-environments.v1.md).

## Scope and seam

### Who builds against this

Host runtime, execution-environment, verification, client UX, and capability-integration maintainers, plus acceptance reviewers qualifying consumer installs.

### What it governs

This contract governs Amplifier-provisioned local execution environments and post-build verification receipts:

1. **Separate browser** — host-local private headless browser (shares the host network and loopback; does not touch the person's desktop or signed-in tabs; never VM-isolated).
2. **Disposable offline clean-room** — per-run VM-isolated environment with all external egress prohibited (for untrusted files and risky inspection).
3. **Disposable internet-only room** — per-run VM-isolated environment with host and local networks blocked and public internet allowed (for clean-install testing of installers that download dependencies).
4. **Resumable Amplifier's own computer** — persistent VM-isolated environment defaulting to internet-only with host and local networks blocked (for ongoing isolated desktop or browser work without hijacking the person's screen or input).
5. **Host container engine** — already-present authorized local container runtime used for multi-service or container-based execution when VM isolation is not required.

### Canonical ownership seam ([Component boundaries CB3](component-boundaries.v1.md))

- **`execution-environments` (this contract)** is the single canonical owner of execution-class definitions, automatic placement rules, VM/network isolation outcomes, host-brokered credential boundaries, guest state reset/wipe semantics, lifecycle durability, and verification receipt states.
- **[Computers](computers.v1.md)** owns computer selection, computer-control execution ownership, live desktop/browser consent, interruption, and view-only screen sharing. While this document remains `DRAFT`, `computers.v1` carries self-contained baseline isolation, credential, and destructive-reset obligations for private computers rather than normatively delegating to a mutable draft; once this contract is promoted to `FROZEN`, `computers.v1` may reference it for the broader multi-class execution model.
- **Independent capability modules** (computer and browser control, isolated execution environments, multi-service environment provisioning, and autonomous verification) retain independent distribution, CLIs, skills, and standalone value outside Amplifier; consumer UI presents plain outcomes and labels (such as **Computers** and **Amplifier's own computer**) rather than internal tool or backend names.

## Normative promises

1. **EE1 — Explicit execution classes, ownership and isolation.**
   Every execution target records its class, isolation boundary, persistence lifetime, and owner:
   - **Separate browser:** host-local private headless browser; shares the host network and loopback; never touches the person's desktop or signed-in tabs; **never** labeled VM-isolated.
   - **Disposable offline clean-room:** VM-isolated environment created fresh per run with all external egress prohibited; destroyed after export/completion; never reused across runs.
   - **Disposable internet-only room:** VM-isolated environment created fresh per run with host and local networks blocked and public internet allowed (for clean-install testing of installers that download dependencies); destroyed after export/completion; never reused across runs.
   - **Resumable Amplifier's own computer:** persistent VM-isolated environment defaulting to internet-only with host and local networks blocked; supports explicitly authorized guest-local website sign-ins; exposes **Forget this computer** with explicit confirmation and a clear reset/recovery state ([Client experience CX8](client-experience.v1.md), never single-click destructive).
   - **Host container engine:** already-present authorized local container runtime using host-kernel container isolation; used for multi-service or container-based execution when VM isolation is not required; per-run containers are cleaned up under lifecycle ownership and **never** labeled VM-isolated.

   Contaminated persistent state from **Amplifier's own computer** is never reused for disposable clean-room or clean-install checks. Disposable per-run rooms and internal container backends stay out of the everyday user-facing **Computers** picker, and consumer copy uses plain, outcome-oriented labels rather than internal policy or runtime jargon.

2. **EE2 — Non-expanding automatic placement.**
   Amplifier selects the narrowest authorized local target automatically (zero routine user strokes) using a deterministic placement hierarchy:
   1. **Separate browser** when only web rendering or browser interaction without VM isolation is required.
   2. **Disposable offline clean-room** when untrusted inputs or strictly offline VM isolation is required.
   3. **Disposable internet-only room** when fresh-OS clean-install verification requiring dependency downloads is required.
   4. **Resumable Amplifier's own computer** when persistent isolated desktop or browser automation without disturbing the user is required.
   5. **Host container engine** when multi-service or container-based execution is required and VM isolation is not required.

   Automatic placement **must not** substitute a host container, a separate browser, or the person's live desktop when VM isolation is required. Placement never expands granted authority, never silently retargets already accepted work, and states in one plain line when exact OS or hardware fidelity is unavailable locally. Subjective tie-breaking preferences among equally compliant substrates are **`NOT-ASSERTABLE`** (Converge §3.3).

3. **EE3 — Observable isolation, network and credential boundaries.**
   Isolation and credential rules are defined by observable fail-closed outcomes rather than prescribed hypervisor, runtime, or transport implementations:
   - **VM-isolated property:** An execution target is **VM-isolated** only when guest code runs on its own kernel inside a hardware-virtualized machine, so the processor enforces the boundary to host memory. A software-emulated machine, a shared-kernel container and a host-local browser never satisfy VM isolation.
   - **Offline clean-room outcome:** All external network egress fails closed across IPv4, IPv6, and DNS resolution. Narrowly scoped, authenticated host-managed control and explicit artifact transfer channels may operate between host and guest provided they cannot route to the host network, host loopback services, or the external internet.
   - **Internet-only outcome** (disposable internet-only room and **Amplifier's own computer**): Policy is enforced outside the guest and fails closed across IPv4, IPv6, DNS resolution, and **post-connect destination validation** (blocking both literal-IP and DNS-rebinding bypasses). Public internet egress is permitted while non-public and host-local destinations are refused, including at least: IPv4 loopback (`127.0.0.0/8`), this network (`0.0.0.0/8`), RFC 1918 private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local (`169.254.0.0/16`), RFC 6598 shared address space (`100.64.0.0/10`), multicast (`224.0.0.0/4`), reserved (`240.0.0.0/4`); IPv6 unspecified (`::/128`), loopback (`::1/128`), unique-local (`fc00::/7`), link-local (`fe80::/10`), multicast (`ff00::/8`), IPv6 addresses that embed a refused IPv4 address (IPv4-mapped, NAT64, 6to4); and all active host-interface addresses and connected host subnets. All cloud and infrastructure metadata endpoints are refused regardless of their address or resolution mechanism.
   - **Credential boundary:** Host/provider credential propagation is strictly separated from guest-local website sign-ins. Model inference for tools running against an environment is strictly **host-brokered**, scoped to the originating work, and revocable on cancellation or Stop; raw provider API keys, host account tokens, and owner credentials are never copied into guest VMs, container environments, or external tool processes. Explicitly authorized website sign-ins entered inside **Amplifier's own computer** remain confined to that guest's persistent state and are destroyed by **Forget this computer**.
   - **Input/output bounds:** Input copies and exported artifacts are explicitly named, path-safe, and size-bounded, and never expose arbitrary user folders or host credentials.

4. **EE4 — Surviving lifecycle guarantees.**
   Cancellation, interruption, restart recovery, physical capacity accounting, cleanup, uncertain-effect reconciliation, and **`unknown-owner` retention** survive host restarts and remain bound to the owning resource (consistent with [Queued tests](../docs/QUEUED-TESTS.md)):
   - An unknown or incomplete launch, dead supervisor, or changed owner records an uncertain outcome and **never** discards its retained owner, even after restart; no age-based deletion or global prune occurs.
   - Automatic stop, export, and removal require a recorded terminal result; cancellation of an admitted run terminates the exact owned resource group and records its actual exit before cleanup.
   - Restart reconciles durable receipts and resumes only authorized cleanup; it never replays an uncertain run to discover its outcome.

5. **EE5 — Truthful execution and verification evidence.**
   Receipts and UI distinguish five explicit verification states and never conflate build or generation success with verified runtime or UI behavior:
   - **`verified (fast deterministic)`** (`verified_fast`) — automated render/load, console/page error, and meaningful primary interaction checks passed on the delivered artifact.
   - **`verified (deep autonomous)`** (`verified_deep`) — multi-step autonomous user-flow verification by an autonomous verification capability passed on the delivered artifact.
   - **`failed`** — verification ran and observed concrete failures, reported with actionable evidence.
   - **`not checked`** (`not_checked`) — artifact generation or build completed without post-build verification.
   - **`unknown/unresolved`** (`unknown`) — verification started or was interrupted, timed out, or encountered truncated telemetry with an uncertain outcome; never reported as passed and never silently replayed.

   **Trigger and spend rules:** Whenever a session produces a runnable web, HTML, or Canvas interactive deliverable and a ready local separate browser exists, Amplifier runs the bounded deterministic load-and-interact check (page render/load, zero console or uncaught page errors, and meaningful primary control interaction within the bounded check budget) before reporting the deliverable verified, without adding routine user strokes; if no ready local separate browser exists or the deliverable cannot be executed interactively, Amplifier does not stall or report a synthetic pass and explicitly records `not checked` with the concrete reason. Non-interactive outputs (prose, static documentation, or code/config edits without a runnable interactive deliverable) do not trigger browser verification. Deep autonomous verification runs only asynchronously in the background or on explicit user request, and never silently spends minutes or model tokens on trivial edits or non-interactive work.

## Surface conformance matrix

Legend: **REQUIRED** (must satisfy full clause), **IDIOM** (satisfies clause using a surface-native mechanism with an explicit disclosed boundary; implementations may not offer more than the contract permits for that surface), **EXCLUDED** (not applicable to this surface; attempting to claim it is a conformance violation).

| Clause / Requirement | Separate browser | Disposable offline clean-room | Disposable internet-only room | Persistent own-computer | Host container engine |
| --- | --- | --- | --- | --- | --- |
| **EE1 — Explicit class & truthful isolation label** | REQUIRED (host-local; never labeled VM-isolated) | REQUIRED (VM-isolated, pristine per run) | REQUIRED (VM-isolated, pristine per run) | REQUIRED (VM-isolated, persistent) | REQUIRED (container-isolated; never labeled VM-isolated) |
| **EE1 — Appears in user-facing Computers picker** | IDIOM (automatic default; optional status visibility) | EXCLUDED (internal per-run target) | EXCLUDED (internal per-run target) | REQUIRED (plain label: **Amplifier's own computer**) | EXCLUDED (internal execution backend) |
| **EE1 — Forget / reset with explicit confirmation & recovery state** | EXCLUDED (stateless per run) | EXCLUDED (destroyed per run) | EXCLUDED (destroyed per run) | REQUIRED (**Forget this computer**) | EXCLUDED (per-run lifecycle cleanup) |
| **EE2 — Eligible when VM isolation is required** | EXCLUDED | REQUIRED | REQUIRED | IDIOM (only when persistent state is explicitly requested; never for clean-room/clean-install) | EXCLUDED |
| **EE3 — Fail-closed offline egress (IPv4/IPv6/DNS)** | EXCLUDED (shares host network) | REQUIRED | EXCLUDED (uses internet-only policy) | EXCLUDED (uses internet-only policy) | IDIOM (only when container network explicitly disabled; still not VM-isolated) |
| **EE3 — Fail-closed internet-only (IPv4/IPv6/DNS/post-connect host & LAN block)** | EXCLUDED | EXCLUDED | REQUIRED | REQUIRED | IDIOM (if configured; never substitutes for VM isolation) |
| **EE3 — Host-brokered inference (zero raw host/provider keys inside target)** | REQUIRED | REQUIRED | REQUIRED | REQUIRED | REQUIRED |
| **EE3 — Bounded named input copy & artifact export** | IDIOM (bounded downloads/screenshots) | REQUIRED | REQUIRED | REQUIRED | REQUIRED |
| **EE4 — Cancellation, restart recovery, capacity accounting & `unknown-owner` retention** | REQUIRED | REQUIRED | REQUIRED | REQUIRED | REQUIRED |
| **EE5 — Explicit 5-state verification receipts & spend/trigger rules** | REQUIRED (`verified (fast deterministic)` primary) | REQUIRED | REQUIRED | REQUIRED | REQUIRED |

## Backlogged

Items intentionally excluded from active `DRAFT` scope until their named promotion triggers are met:

1. **Linked-device placement (cross-OS / remote hardware routing):**
   - **Promotion trigger:** Ratification of Constellation's [Cross-device execution capabilities](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/execution-capabilities.md) contract **and** demonstrated end-to-end single-device vertical slice for `EE1`–`EE5`.
   - **Mandatory invariant upon promotion:** Peer linkage alone never authorizes workload placement, remote execution, or data transfer; separate explicit authorization is required, and absence of linked peers never degrades single-device operation.
2. **Managed Linux guest hosting multi-service container environments (without a separately installed host container engine):**
   - **Promotion trigger:** Demonstrated cross-platform hardware-accelerated guest VM boot (without software-emulation fallback) and host-enforced internet-only egress enforcement across supported desktop platforms (macOS, Linux, and Windows).
3. **Native macOS / Windows guest pools for OS-exact local verification:**
   - **Promotion trigger:** License-clean host virtualization support and qualified lifecycle/artifact verification per OS.

## Reserved

Explicitly out of v1 scope (require a separate proposal):

- Multi-tenant or shared organizational VM pools.
- Remote cloud-hosted execution backends or automatic paid remote compute provisioning.
- Changes to `amplifier-core`.

## Conformance and Freeze Bar

This document is **`DRAFT`** and is **not** `FROZEN`. Per Converge Protocol §5 (*From draft to locked: the lock bar (Freeze Bar)*), all four conditions below must hold — nothing substitutes for any of them — and only the intent steward marks a document locked (`FROZEN`):

1. **The spec is written.**
2. **A machine-checkable conformance kit exists, with at least one discriminating good/bad fixture pair.** *(Covering every `EE1`–`EE5` clause and every `REQUIRED`/`EXCLUDED` cell in the surface conformance matrix, with subjective tie-breakers explicitly marked `NOT-ASSERTABLE`.)*
3. **At least one real implementation passes it.**
4. **A worked example exists end-to-end.**

Only after all four conditions hold does the intent steward issue an explicit `FROZEN` ratification decision.

### Additional release qualification (additive; does not substitute for §5 Freeze Bar)

Beyond the four §5 Freeze Bar conditions required to lock this contract, multi-platform consumer release qualification verifies:

- **Cross-platform consumer installs:** Fresh consumer macOS, Windows, and Linux installs operate separate-browser checks and default managed environments with zero separately installed developer toolchains or third-party container engines; supported hosts prove hardware-accelerated VM boot (no software-emulation fallback); guest computer and browser control operates over a host-private control channel; IPv4, IPv6, DNS, and post-connect destination probes confirm fail-closed offline and internet-only boundaries.
- **Credential, lifecycle, and UX verification:** Inspection of guest environment variables, filesystem, and logs during host-brokered verification confirms zero raw provider keys or owner tokens; mid-run cancellation and host restarts preserve `unknown-owner` retention, release confirmed capacity, and leak zero VMs or containers; **Forget this computer** enforces explicit confirmation, displays clear recovery state, and wipes guest state; disposable per-run rooms and internal container backends never appear in the **Computers** picker.
- **Cross-contract consistency review:** Independent review confirms alignment with [Client experience (CX8)](client-experience.v1.md), [Component boundaries](component-boundaries.v1.md), [Computers](computers.v1.md), and [Queued tests](../docs/QUEUED-TESTS.md).

## Non-normative migration note

Existing queued-check scheduling, durability, physical capacity accounting, cancellation, and `unknown-owner` recovery guarantees documented in [Queued tests](../docs/QUEUED-TESTS.md) remain in effect across any backend evolution. This contract neither grants permission nor retires existing execution backends; any future retirement of legacy remote or container-VM runners, package allowlists, qualification flows, or legacy environment configuration requires separate implementation evidence and explicit authorization.

## Decision

- **DRAFT scope decision:** **Ratified as `DRAFT`** by intent steward on `2026-12-18` (ratification receipt recorded in the [evidence record](../docs/architecture/evidence/execution-environments.v1.md)).
- **Freeze Bar gate:** Remains **`DRAFT`** (not `FROZEN`) until all four Converge §5 Freeze Bar conditions above are satisfied and the intent steward issues an explicit `FROZEN` promotion decision.

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-18 | Initial `EE1`–`EE5` candidate proposal. | See [evidence record](../docs/architecture/evidence/execution-environments.v1.md) (baseline fresh-install audit and virtualization check). |
| 2026-12-18 | Reworked to full Converge §3.2 `DRAFT` anatomy (not requesting `FROZEN` promotion); added `REQUIRED`/`IDIOM`/`EXCLUDED` surface conformance matrix, **Backlogged** (moving linked-device placement behind Constellation's cross-device execution-capabilities contract), **Reserved**, and 4-condition **Freeze Bar**; split disposable offline clean-room vs disposable internet-only room vs resumable own-computer vs non-VM separate browser; replaced implementation flags in `EE3` with observable fail-closed IPv4/IPv6/DNS/post-connect outcomes; preserved `unknown-owner` retention in `EE4` and moved legacy-backend notes to non-normative migration note; formalized 5-state verification receipts and deep-check spend/trigger rules in `EE5`. | Independent review against Converge §3.2/§3.3/§5, [Queued tests](../docs/QUEUED-TESTS.md), [Client experience (CX8)](client-experience.v1.md), and [Component boundaries (CB3)](component-boundaries.v1.md). |
| 2026-12-18 | Restored verbatim Converge §5 four-condition Freeze Bar (moving multi-platform qualification checks into an additive `Additional release qualification` subsection), replaced vague `EE5` fast-check trigger with an explicit falsifiable trigger and `not checked` rule, and removed draft-delegation wording from the `computers.v1` seam note. | Protocol-authority review against Converge §5. |
| 2026-12-18 | Published the Execution environments v1 `DRAFT` contract from the ratified candidate proposal upon intent-steward DRAFT scope ratification; status remains `DRAFT` pending Converge §5 Freeze Bar satisfaction. | Intent-steward ratification authorization (receipts recorded in [evidence record](../docs/architecture/evidence/execution-environments.v1.md)). |
| 2026-12-19 | Linked Backlogged #1 directly to the merged Constellation [Cross-device execution capabilities](https://github.com/microsoft/amplifier-constellation/blob/main/contracts/execution-capabilities.md) contract. | `microsoft/amplifier-constellation#98` merged. |
| 2026-12-19 | Modularized `DRAFT` contract: moved concrete implementation evidence, tool/runtime/hypervisor names, source paths, commit SHAs, and PR receipts to the linked non-normative [evidence record](../docs/architecture/evidence/execution-environments.v1.md); added the fifth execution class (`Host container engine`) to `EE1`; defined VM isolation strictly by separate guest kernel inside a hardware-virtualized machine (excluding software-emulated machines, shared-kernel containers, and host-local browsers, and disallowing software-emulation fallback in Backlogged #2 and release qualification); expanded `EE3` internet-only refused destinations (`including at least:`, `0.0.0.0/8` "this network", `RFC 6598`, multicast/reserved, `::/128`, IPv6 addresses embedding refused IPv4 addresses including IPv4-mapped/NAT64/6to4, connected host subnets, and semantic refusal of all cloud and infrastructure metadata endpoints); updated `EE5` with state identifiers (`verified_fast`, `verified_deep`, `not_checked`, `unknown`), truncated-telemetry handling under `unknown/unresolved`, and meaningful primary interaction checks; clarified the surface conformance matrix `IDIOM` ceiling; preserved all `EE1`–`EE5` guarantees without modifying any locked contract. | Modularity review against [Vision and contracts](../docs/vision-and-contracts.md) and Converge writing guidance; evidence preserved in [evidence record](../docs/architecture/evidence/execution-environments.v1.md). |
