# Execution environments — v1 (DRAFT)

- **Status:** `DRAFT` (candidate scope — **not** requesting `FROZEN` promotion yet; see [Conformance and Freeze Bar](#conformance-and-freeze-bar))
- **Clause prefix:** **EE**
- **Owner:** `amplifier-unified`
- **Parent:** [Unified family vision](../docs/architecture/VISION.md)
- **Subordinate to:** [Component boundaries](component-boundaries.v1.md), [Client experience (CX8)](client-experience.v1.md), and [Computers through Amplifier Reach](computers.v1.md)

Proposed obligations only; no locked contract has been modified and no `amplifier-core` change is required.

## Evidence motivating this draft

### Measured live

- **Fresh-install OOTB audit (`amplifier-unified 0.145.9`, stock consumer macOS):**
  Cold startup on an isolated `--data-dir` yielded `0` ready devices, `0` enabled environments, and `0` installed platform smart tools:
  - Sandbox auto-enable was dead code (`amplifier_web/default_environment_bootstrap.py:187-189` checked `status != "ready"` while `amplifier_web/sandbox_environments.py:256,263` only ever returns `"configured"`).
  - Smart Tool installation created Python 3.9.6 venvs on macOS against a `Python>=3.13,<3.15` requirement (`amplifier_web/smart_tools.py:814-815`) and hardcoded POSIX `venv/bin/python` (`amplifier_web/smart_tools.py:807`).
  - Local containerized environments were hard-blocked outside Linux (`amplifier_web/task_environments.py:50`, `SUPPORTED_HOST = sys.platform.startswith('linux')`) even when Docker, OrbStack, or Colima was running.
  - Consumer settings buried setup five clicks deep under developer terminology (`Incus`, `baselineId`, `argv`).
- **Apple Silicon HVF execution check (`runtime/sandbox/bin/qemu-system-aarch64`, QEMU 11.1.4):**
  Verified `com.apple.security.hypervisor: true` is already signed on Amplifier's bundled QEMU binary; ran live HVF (`HVF cumulative execution time: 0.347s`, zero TCG fallback), booted UEFI, and suspended/resumed in `514 ms` (`1047.6 MiB/s`).

### Source-inspected as feasible (not yet demonstrated end-to-end)

- **Zero-NIC virtio-serial gateway:** `sandbox-computer` (`src/sandbox_computer/engines/network_stream.py` and `src/sandbox_computer/engines/gateway.py`) implements a multiplexed virtio-serial transport that can support both host-private Reach control and host-enforced internet-only egress without guest NICs or root privileges; end-to-end macOS/Windows execution has not yet been demonstrated.
- **Reach forwarded-port host check:** `amplifier-smart-tool-reach` (`common/amplifier_reach/server.py:105-109`) currently rejects forwarded ports with `403 host_rejected` (`port != handler.server.server_port`), requiring an upstream fix before Reach-in-Sandbox operates end-to-end.
- **Cross-platform Sandbox probes & networking:** `sandbox-computer` (`src/sandbox_computer/engines/network.py:19-20`) is currently Linux-host-only (`platform.system() == "Linux"` + `ip` + `pidfd`), and `src/sandbox_computer/engines/qemu.py:66` probes `/dev/kvm` unconditionally on macOS.

## Scope and seam

### Who builds against this

Host runtime, environment/sandbox, verification, client UX, and smart-tool integration maintainers, plus acceptance reviewers qualifying consumer installs.

### What it governs

This contract governs Amplifier-provisioned local execution environments and post-build verification receipts:

1. **Separate browser** — host-local private headless browser (shares the host network/loopback; does not touch the person's desktop or signed-in tabs; never VM-isolated).
2. **Disposable offline clean-room** — per-run isolated VM with all external egress prohibited (for untrusted files and risky inspection).
3. **Disposable internet-only room** — per-run isolated VM with host and local networks blocked and public internet allowed (for clean-install testing of installers that download dependencies, matching Sandbox's `installer` profile).
4. **Resumable Amplifier's own computer** — persistent isolated VM defaulting to internet-only with host and local networks blocked (for ongoing isolated desktop/browser work without hijacking the person's screen or input).
5. **Host container engine** — already-present authorized local container runtime (Docker, OrbStack, Colima, Podman) used for multi-service or container-based execution when VM isolation is not required.

### Canonical ownership seam ([Component boundaries CB3](component-boundaries.v1.md))

- **`execution-environments` (this contract)** is the single canonical owner of execution-class definitions, automatic placement rules, VM/network isolation outcomes, host-brokered credential boundaries, guest state reset/wipe semantics, lifecycle durability, and verification receipt states.
- **`contracts/computers.v1.md`** owns computer selection, Amplifier Reach execution ownership, live desktop/browser consent, interruption, and view-only screen sharing; it references this contract for isolation, network policy, credential brokerage, and reset semantics rather than duplicating them.
- **Standalone smart tools** (`sandbox`, `reach`, `digital-twin-universe`, `reality-check`) retain independent CLIs, skills, and standalone value outside Amplifier; consumer UI presents plain outcomes and labels rather than internal tool names.

## Normative promises

1. **EE1 — Explicit execution classes, ownership and isolation.**
   Every execution target records its class, isolation boundary, persistence lifetime, and owner:
   - **Separate browser:** host-local headless browser; shares the host network and loopback; never touches the person's desktop or signed-in tabs; **never** labeled VM-isolated.
   - **Disposable offline clean-room:** isolated VM created fresh per run with all external egress prohibited; destroyed after export/completion; never reused across runs.
   - **Disposable internet-only room:** isolated VM created fresh per run with host and local networks blocked and public internet allowed (for clean-install testing of installers that download dependencies); destroyed after export/completion; never reused across runs.
   - **Resumable Amplifier's own computer:** persistent isolated VM defaulting to internet-only with host and local networks blocked; supports explicitly authorized guest-local website sign-ins; exposes **Forget this computer** with explicit confirmation and a clear reset/recovery state ([Client experience CX8](client-experience.v1.md), never single-click destructive).
   Contaminated persistent state from **Amplifier's own computer** is never reused for disposable clean-room or clean-install checks. Disposable per-run rooms stay out of the everyday user-facing computer picker, and consumer copy uses plain, outcome-oriented labels rather than internal policy or runtime jargon.

2. **EE2 — Non-expanding automatic placement.**
   Amplifier selects the narrowest authorized local target automatically (zero routine user strokes) using a deterministic placement hierarchy:
   1. **Separate browser** when only web rendering or browser interaction without VM isolation is required.
   2. **Disposable offline clean-room** when untrusted inputs or strictly offline VM isolation is required.
   3. **Disposable internet-only room** when fresh-OS clean-install verification requiring dependency downloads is required.
   4. **Resumable Amplifier's own computer** when persistent isolated desktop or browser automation without disturbing the user is required.
   5. **Host container engine** when multi-service or container-based execution is required and VM isolation is not required.

   Automatic placement **must not** substitute a host container, a separate browser, or the person's live desktop when VM isolation is required. Placement never expands granted authority, never silently retargets already accepted work, and states in one plain line when exact OS or hardware fidelity is unavailable locally. Subjective tie-breaking preferences among equally compliant substrates are **`NOT-ASSERTABLE`** (Converge §3.3).

3. **EE3 — Observable isolation, network and credential boundaries.**
   Isolation and credential rules are defined by observable fail-closed outcomes rather than prescribed hypervisor CLI flags:
   - **Offline clean-room outcome:** All external network egress fails closed across IPv4, IPv6, and DNS resolution. Narrowly scoped, authenticated host-managed control and explicit artifact transfer channels may operate between host and guest provided they cannot route to the host network, host loopback services, or the external internet.
   - **Internet-only outcome** (disposable internet-only room and **Amplifier's own computer**): Policy is enforced outside the guest and fails closed across IPv4, IPv6, DNS resolution, and **post-connect destination validation** (blocking both literal-IP and DNS-rebinding bypasses). Public internet egress is permitted while loopback (`127.0.0.0/8`, `::1`), RFC 1918 private ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), link-local (`169.254.0.0/16`, `fe80::/10`), CGNAT/Tailscale (`100.64.0.0/10`), cloud metadata endpoints (`169.254.169.254`, `fd00:ec2::254`), IPv6 unique-local (`fc00::/7`), and all active host-interface addresses are refused.
   - **Credential boundary:** Host/provider credential propagation is strictly separated from guest-local website sign-ins. Model inference for tools running against an environment is strictly **host-brokered**, scoped to the originating work, and revocable on cancellation or Stop; raw provider API keys, host account tokens, and owner credentials are never copied into guest VMs, container twins, or external tool processes. Explicitly authorized website sign-ins entered inside **Amplifier's own computer** remain confined to that guest's persistent state and are destroyed by **Forget this computer**.
   - **Input/output bounds:** Input copies and exported artifacts are explicitly named, path-safe, and size-bounded, and never expose arbitrary user folders or host credentials.

4. **EE4 — Surviving lifecycle guarantees.**
   Cancellation, interruption, restart recovery, physical capacity accounting, cleanup, uncertain-effect reconciliation, and **`unknown-owner` retention** survive host restarts and remain bound to the owning resource (consistent with [Queued tests](../docs/QUEUED-TESTS.md)):
   - An unknown or incomplete launch, dead supervisor, or changed owner records an uncertain outcome and **never** discards its retained owner, even after restart; no age-based deletion or global prune occurs.
   - Automatic stop, export, and removal require a recorded terminal result; cancellation of an admitted run terminates the exact owned resource group and records its actual exit before cleanup.
   - Restart reconciles durable receipts and resumes only authorized cleanup; it never replays an uncertain run to discover its outcome.

5. **EE5 — Truthful execution and verification evidence.**
   Receipts and UI distinguish five explicit verification states and never conflate build or generation success with verified runtime or UI behavior:
   - **`verified (fast deterministic)`** — automated render/load, console/page error, and key interaction checks passed on the delivered artifact.
   - **`verified (deep autonomous)`** — multi-step autonomous user-flow verification (e.g., Reality Check) passed on the delivered artifact.
   - **`failed`** — verification ran and observed concrete failures, reported with actionable evidence.
   - **`not checked`** — artifact generation or build completed without post-build verification.
   - **`unknown/unresolved`** — verification started or was interrupted/timed out with uncertain outcome; never reported as passed and never silently replayed.

   **Trigger and spend rules:** Fast deterministic checks run automatically before presentation for interactive deliverables when fast and available, without stalling non-interactive work or adding routine user strokes. Deep autonomous verification runs asynchronously in the background or on explicit user request, and never silently spends minutes or model tokens on trivial edits or non-interactive work.

## Surface conformance matrix

Legend: **REQUIRED** (must satisfy full clause), **IDIOM** (satisfies clause using surface-native mechanism with explicit disclosed boundary), **EXCLUDED** (not applicable to this surface; attempting to claim it is a conformance violation).

| Clause / Requirement | Separate browser | Disposable offline clean-room | Disposable internet-only room | Persistent own-computer | Host container engine |
| --- | --- | --- | --- | --- | --- |
| **EE1 — Explicit class & truthful isolation label** | REQUIRED (host-local; never labeled VM-isolated) | REQUIRED (VM-isolated, pristine per run) | REQUIRED (VM-isolated, pristine per run) | REQUIRED (VM-isolated, persistent) | REQUIRED (container-isolated; never labeled VM-isolated) |
| **EE1 — Appears in user-facing computer picker** | IDIOM (automatic default; optional status visibility) | EXCLUDED (internal per-run target) | EXCLUDED (internal per-run target) | REQUIRED (plain label: **Amplifier's own computer**) | EXCLUDED (internal execution backend) |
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
   - **Promotion trigger:** Ratification of `amplifier-constellation/contracts/execution-capabilities.v1.md` **and** demonstrated end-to-end single-device vertical slice for `EE1`–`EE5`.
   - **Mandatory invariant upon promotion:** Peer linkage alone never authorizes workload placement, remote execution, or data transfer; separate explicit authorization is required, and absence of linked peers never degrades single-device operation.
2. **Managed Linux guest hosting container twins (DTU-in-guest on macOS/Windows without Docker Desktop):**
   - **Promotion trigger:** Demonstrated cross-platform hardware-accelerated guest boot (HVF/KVM/WHPX) and host-enforced internet-only gateway on macOS, Linux, and Windows.
3. **Native macOS / Windows guest pools for OS-exact local verification:**
   - **Promotion trigger:** License-clean host virtualization support and qualified lifecycle/artifact verification per OS.

## Reserved

Explicitly out of v1 scope (require a separate proposal):

- Multi-tenant or shared organizational VM pools.
- Remote cloud-hosted execution backends or automatic paid remote compute provisioning.
- Changes to `amplifier-core`.

## Conformance and Freeze Bar

This document is **`DRAFT`** and does **not** request promotion to `FROZEN`. Promotion from `DRAFT` to `FROZEN` requires demonstrating all four Converge Freeze Bar conditions:

1. **Unambiguous, falsifiable acceptance suite:** Every clause (`EE1`–`EE5`) and every `REQUIRED`/`EXCLUDED` cell in the surface conformance matrix has automated positive and negative checks, with subjective tie-breakers explicitly marked `NOT-ASSERTABLE`.
2. **Cross-platform end-to-end runtime evidence:** Fresh consumer macOS, Windows, and Linux installs operate separate-browser checks and default managed environments with zero user-installed `uv`, `git`/Xcode CLT, or Docker Desktop; Apple Silicon proves HVF-forced boot (no silent TCG fallback); Reach-in-Sandbox operates over a host-private transport; IPv4, IPv6, DNS, and post-connect destination probes confirm fail-closed offline and internet-only boundaries.
3. **Credential, lifecycle, and UX verification:** Inspection of guest environment variables, filesystem, and logs during host-brokered verification confirms zero raw provider keys or owner tokens; mid-run cancellation and host restarts preserve `unknown-owner` retention, release confirmed capacity, and leak zero VMs/containers; **Forget this computer** enforces explicit confirmation, displays clear recovery state, and wipes guest state; disposable clean-rooms never appear in the computer picker.
4. **Independent conformance review and ratification:** Independent review verifies consistency with [Client experience (CX8)](client-experience.v1.md), [Component boundaries](component-boundaries.v1.md), [Computers through Amplifier Reach](computers.v1.md), and [Queued tests](../docs/QUEUED-TESTS.md), followed by an explicit intent-steward freeze decision.

## Non-normative migration note

Existing `workspace.tests.submit` scheduling, durability, physical capacity accounting, cancellation, and `unknown-owner` recovery guarantees documented in [Queued tests](../docs/QUEUED-TESTS.md) remain in effect across any backend evolution. This contract neither grants permission nor retires existing runners; any future retirement of legacy SSH/Incus runners, Incus package allowlists, whole-venv qualification flows, or dual environment configuration files requires separate implementation evidence and explicit authorization.

## Decision

- **Decision requested from intent steward (DRAFT review):** **ratify DRAFT scope**, **ratify as edited**, or **decline (with reason)**.
- **Publication gate:** Candidate draft only; remains `DRAFT` until all four Freeze Bar conditions above are demonstrated and promoted separately.

## Changelog

| Date | Change | Evidence |
| --- | --- | --- |
| 2026-12-18 | Initial `EE1`–`EE5` candidate proposal. | Live `0.145.9` fresh-Mac OOTB audit and Apple Silicon HVF check; proposed checks are acceptance obligations, not yet full-fleet release evidence. |
| 2026-12-18 | Reworked to full Converge §3.2 `DRAFT` anatomy (not requesting `FROZEN` promotion); separated measured-live vs source-inspected-feasible evidence; added `REQUIRED`/`IDIOM`/`EXCLUDED` surface conformance matrix, **Backlogged** (moving linked-device placement behind Constellation `execution-capabilities.v1`), **Reserved**, and 4-condition **Freeze Bar**; split disposable offline clean-room vs disposable internet-only room vs resumable own-computer vs non-VM separate browser; replaced hypervisor CLI flags in `EE3` with observable fail-closed IPv4/IPv6/DNS/post-connect outcomes; preserved `unknown-owner` retention in `EE4` and moved Incus notes to non-normative migration note; formalized 5-state verification receipts and deep-check spend/trigger rules in `EE5`. | Protocol-authority, Astra 6.3, and Fable 5.2 review findings against Converge §3.2/§3.3/§5, `docs/QUEUED-TESTS.md`, `contracts/client-experience.v1.md` (CX8), and `contracts/component-boundaries.v1.md` (CB3). |
