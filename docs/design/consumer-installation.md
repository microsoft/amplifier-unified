# Complete consumer installations

User-directed implementation, November 28, 2026. This document records the
accepted direction and current implementation boundaries; it is not an installer
download page or a claim of native acceptance.

## Product and ownership

`amplifier-unified` releases own standalone Mac, Windows and Linux host payloads.
WSL uses the Linux payload in a selected distribution. The selected web client is
already packaged and served by the host; no separate web service or installer is
needed. A person can install that site as a PWA. Headless installation does not
open a browser or require a companion.

The full Mac/Windows download combines the native application with the exact
canonical host payload. It offers using this computer or connecting to another;
connecting remotely does not install an unnecessary host. Existing installations
are reused through their supported installation interface. Tempo remains an
ordinary optional presentation preference. The client and host can update
independently, with one update owner per installation.

The native client owners remain `microsoft/amplifier-client-macos` and
`bkrabach/amplifier-client-windows`. Changes to their first-run UI, signing and
updater pipelines belong there. Composition staging in this repository is a
reusable build step, not a second client source owner.

## Complete payloads

Build environments acquire and resolve dependencies. Consumer installation and
updates use complete verified payloads; neither invokes a network package
resolver. Include the app, selected web assets, private Python, host dependencies,
standard worker dependencies, required source/module contents, tools and notices.
A base-app import alone does not prove first-chat readiness.

The private Python preparation helper is reused from Constellation at an exact
recorded revision. It runs only at build time. Target families are Darwin,
Windows and Linux on x86_64 and aarch64. Linux distribution/ABI coverage and WSL
lifecycle are qualified explicitly, not inferred from the existence of a tarball.

Bundles contain `bundle.json` and an exact file inventory with hashes and modes.
The release-delivery digest is separate from that inventory: an arbitrary local
inventory cannot establish a trusted release. Application/user data, credentials,
TLS private keys and installed extensions never come from a shared release image.

The full desktop package embeds the original host payload in a sealed `host.zip`
without rebuilding it. Host native code must be signed before its inventory and
archive are made. Mac embedding precedes final outer-app signing/notarization;
outer signing cannot rewrite the compressed host files. Windows composition
precedes installer signing. Both archive and manifest digests are retained.
Consumer signing is not established by a successful composition test.

Windows distribution remains an unsigned private preview under the user's
November 28 decision. No Windows signing certificate or account is configured;
paid enrollment is deferred. Microsoft's Artifact Signing lists a $9.99 monthly
Basic tier and requires identity validation. SignPath Foundation offers free
signing for eligible open-source projects, subject to its admission and project
conditions; eligibility or immediate availability is not assumed. Neither a
private-preview label nor a signature settles an antivirus detection. Retain
scanner results and resolve the detected or inconclusive outcome before another
installer attempt. The signed/notarized Mac path remains separate.

The full Windows desktop installer is a new executable, so the embedded host's
scan does not qualify it. The composition workflow uses the same Defender owner
to scan that exact outer installer before running it, and verifies its unchanged
bytes again before candidate handoff. Its separate `windows-desktop-defender-scan.json`
binds the client and host selections, original installer/composition receipts,
compiler and build inputs, and scanner/definition observations. Missing, changed,
detected, unavailable or inconclusive results do not qualify delivery. Retained
failed artifacts remain diagnostic evidence; neither this scan nor a clean
private preview establishes signing, reputation or Windows 11 UI acceptance.
If the hosted image had older definitions, the retained-desktop scan workflow
uses the same scanner and normal definition-refresh owner on the unchanged EXE.
It pins the original successful composition and selection digest, keeps both
observations, and never rebuilds, installs or launches the artifact.

## Installation, updates and extensions

The host setup entrypoint returns a bounded machine-readable receipt:
installation identity, app version, host lifecycle owner, data directory, HTTPS
endpoints, public trust material and CLI/ACP entrypoint. It supports headless
operation and the native client's first-run flow. A repeat call must retain the
same host and its data. Platform startup registration, trust setup and uninstall
are reversible installation operations, with failures reported in ordinary words.

Complete-bundle preparation integrates with Unified's existing candidate checks,
active-work handling, activation and rollback. It must not add a competing updater
or replace a running environment in place. The serving version and installed
extension choices remain usable after a failed candidate preparation. A released
payload is immutable; writable state lives separately. Independent module/tool
updates and custom sources/pins remain supported, including their explicit
advanced network dependency needs. Packaged optional capabilities also carry
their dependency closure and do not re-resolve the whole app on the user's PC.

### Using an existing POSIX installation

`consumer_adoption.prepare_existing` is an explicit setup API for replacing a
legacy application while keeping its existing app, shared configuration/history,
native session ownership and workspace directories. It qualifies the selected
complete payload in a separate installation folder. It never regenerates TLS,
changes origins, copies a database into another data root, or copies a virtual
environment. Ordinary fresh installation remains unchanged. Native first-run
discovery and presentation of this API are separate, unfinished integration work;
they are not required to invoke the qualified setup API for an authorized cutover.

Preparation retains a consistent private SQLite backup, the small app config,
exact shared configuration files that startup migrations can touch, and the
original service/generation records. Shared native history and immutable runtime
environments stay in place; setup does not archive the entire shared store.
Existing independently selected component generations stay selected. Before
adoption, the existing offline worker qualification must start and reopen that
retained interpreter with the new app, using synthetic state and no provider or
network calls. A missing or incompatible retained worker prevents replacement;
setup does not silently replace custom component choices with packaged defaults.

After the normal service owner stops an idle host, `activate_existing` takes the
existing exclusive repair lock and native writer leases. It compares the saved
Stop, task/execution and queued-message revisions, settings, certificates and schema, and refuses
changed work or an unfinished update. The canonical generation owner unselects
only the exact saved old application pointer; its original bootstrap and
generation files remain recoverable. Setup binds the new stable launcher to the
same writable paths, then uses the normal service replacement and authenticated
readiness owner. The saved installation identity separately binds those paths;
editing just the installation record cannot redirect shared history.

An uncertain service replacement is retained and can be inspected through
`observe_existing`; activation never repeats an uncertain service effect.
`rollback_existing` requires the normal service owner to stop the replacement
first, then restores only unchanged original bindings and service registration.
It starts neither host and never restores the database backup over newer work.
New Stop, task/queue/config/schema changes or a newer application pointer prevent
rollback and remain available for recovery. Certificate/browser trust is
independent of application adoption and is not broadened by these operations.

Constellation can use the same installer/receipt contract rather than copy setup
logic. Preserve `amplifier-unified acp` attachment to the continuing host. Do not
turn the native client into another agent runtime. Constellation's own Companion
is a separate product from Unified's Tempo.

## HTTPS and DHCP continuity

Every new consumer host uses HTTPS, including loopback. Listen on `0.0.0.0` and
`::` to cover every available IPv4/IPv6 interface without saving DHCP addresses or
requiring people to select Ethernet, Wi-Fi or Tailscale. An unavailable address
family must not prevent the other family from working. Keep precise certificate,
Host/Origin and sign-in checks; listening on all interfaces does not make every
incoming origin trusted. Use the existing installation
identity, generate private certificate material on that computer, establish
platform/browser trust through supported mechanisms, and renew without losing
identity. A publicly trusted localhost certificate is not available; distributing
one shared private key with the application is not a solution. A native client's
certificate pin does not automatically establish browser/PWA trust.

The installation identity is stable; IP addresses are routes. LAN discovery,
Tailscale discovery and local access resolve that identity to current eligible
routes. Prefer a stable origin/name whose addresses can change, preserving saved
PWA installations, sign-in and native-client drafts. When an origin must change,
the migration must authenticate the saved installation and explicitly preserve
pending deliveries; simply rewriting a saved reply's target is incorrect.

No consumer step requires a static IP, an interface name, a subnet, a known port
on another computer or a hand-entered Tailscale address. Display friendly computer
names and remember approved installations. Automatically rediscover known hosts
after address changes. Keep loopback independent of LAN/VPN listener availability;
retry an unavailable route without restarting the whole host. Pairing and ongoing
discovery are separate from creating a network route or authorizing a new peer.
An isolated Wi-Fi network or firewall can prevent direct reachability; the UI
must detect that accurately and offer supported remote-access choices rather than
pretend discovery makes the network reachable.

### Windows network permission

Consumer setup offers one optional Windows-owned administrator confirmation to
allow access from other devices. This narrowly supersedes earlier Windows design
statements that prohibited every elevation request: installing the app, its
service and user data remains non-elevated and per-user. The isolated permission
operation changes only the exact recorded inbound rules; it never changes the
machine's network profiles, execution policy, firewall enablement or existing
user/managed block rules. Declining keeps local use available and is remembered.
The Start-menu status entry offers an explicit review action for a later change.

The rules bind this installation's saved HTTPS port and Windows user SID, rather
than a changing application-generation executable. LAN scope is `LocalSubnet`
on all Windows profiles, including Public Wi-Fi; the native explanation says so.
A separate HTTPS rule permits the standard Tailscale IPv4/IPv6 source ranges,
while the Tailscale owner still decides eligible actual routes and certificate
names. Discovery permits only UDP5353 from `LocalSubnet` for that same user.
No stable address, interface name or per-update consent is required. A port rule
does not reserve a port: another process belonging to the same user could reuse
it while Amplifier is stopped. Actual task/listener ownership and authenticated
local HTTPS are checked before requesting permission.

Private receipts bind the exact rules and outcomes. Readback uses both persistent
and active Windows policy, including the SID filter. Existing changed rules are
preserved; an indeterminate operation is inspected on subsequent starts, not
repeated automatically. A changed saved port needs explicit removal/review of
its old rule. Uninstall removes only those exact rules through Windows consent;
if Windows retains them, the installation and its receipt remain for recovery.
Rule readback is not evidence that a remote packet can arrive. Hosted native
policy checks, actual cross-account filtering, UAC interaction and real-device
LAN/Tailscale reachability remain separate qualification evidence.

Existing draft Unified #2525 / client #126 supply useful installation identity,
pairing and route verification. Their peer listener is Linux IPv4, uses an exact
saved interface/address and serves peer APIs, not the PWA. Their manual temporary
Avahi discovery and pinned peer certificate do not satisfy this new consumer
networking requirement. Extend the canonical implementation; do not introduce a
second peer/grant ledger or claim its existing test as DHCP acceptance.

For supplied domains, private/enterprise CAs and reverse proxies, preserve exact
origins and verified HTTPS through the proxy to Unified. Tailscale is optional.
The consumer listener now observes an installed, logged-in Tailscale node and
offers its exact HTTPS-enabled MagicDNS name on the same port. Tailscale issues
and caches that name's public certificate; Unified reloads a renewed certificate
through SNI without changing its local CA or restarting the host. Exact Host and
Origin admission follows the currently eligible route. Login, enabling tailnet
HTTPS, Serve/Funnel and global network configuration remain Tailscale-owned;
missing permission or an unavailable tailnet leaves local and LAN access intact.
The guided setup page can show the resulting secure address without requiring
someone to enter an IP. A valid certificate and observed node do not prove remote
reachability. A changed MagicDNS name is a changed browser origin; existing PWA
storage and pending native-client deliveries still require the authenticated
installation-continuity flow described above, not an automatic origin rewrite.
This uses Tailscale's documented [certificate command and renewal ownership](https://tailscale.com/docs/reference/tailscale-cli#cert)
and [HTTPS enablement](https://tailscale.com/docs/how-to/set-up-https-certificates);
it does not replace those owners with a local certificate for a public name.
For WSL, configure reachability from Windows and trust in the Windows browser,
not only inside Linux. Distinguish startup at sign-in from always-on unattended
operation and behavior when the WSL distribution is stopped.

The Linux installer offers `--windows-sign-in` for an existing WSL distribution
with its user service manager available. This registers a least-privilege task
for the current Windows account, bound to the exact distro, Linux account and
installed launcher. It starts one attached WSL invocation; the existing Linux
user service remains the sole host owner. The invocation exits if that service
stops or registration is removed. There is no restart-on-failure, repeated logon
polling, global WSL setting change or automatic revival of a stopped distro.
This provides background availability after Windows sign-in, not unattended
operation before anyone signs in. Ordinary `--headless`, `--foreground` and
`--no-start` remain available; the latter two do not register Windows startup.

The installed launcher exposes `--consumer-wsl-startup status|start|remove`.
Its result also identifies the Windows-side status helper, which reads the task
and WSL inventory without entering or booting the distro. A stopped distro is
reported as stopped, not healthy. Explicit Start or the next enabled sign-in
trigger can start it again. Removing registration ends only the attached
keepalive and removes its exact task/helper; it does not terminate the distro or
the Linux host. Existing custom tasks or changed bindings are preserved.
An isolated task replay qualifies that action, not an actual Windows sign-in or
before-login service. Microsoft documents that
[systemd services do not keep a WSL instance alive](https://devblogs.microsoft.com/commandline/systemd-support-is-now-available-in-wsl/).

### Connecting a browser on another computer

Accepted consumer direction, November 28: a Windows-hosted PWA must be easy to
open in Edge on a Mac, and a Mac-hosted PWA must be equally easy to open on
Windows. Installing the host's certificate on its own computer does not complete
that journey. The receiving computer must establish trust too.

The native app and a small, separately installable connection helper share one
flow: choose the named host, confirm it against the originating host, accept the
ordinary operating-system connection prompt, then open the PWA. A PWA-only user
can use the helper without installing another host or the companion experience.
The ordinary flow has no terminal commands, certificate-file selection, Keychain
navigation, thumbprint copying or requests to bypass browser warnings. A system
authentication prompt remains the operating system's own interaction; declining
it leaves setup incomplete and retryable.

The host supplies public root/server certificates, its existing installation ID
and stable HTTPS origin. The helper authenticates that offer through the user's
host-confirmation flow before touching a trust store. Discovery labels and a
digest carried inside the same downloaded offer are not that confirmation. No
private key or browser sign-in credential is transferred. Trust installation and
browser sign-in are distinct steps. Connection records retain the exact trusted
root so Forget can target that certificate, with shared-use accounting, instead
of deleting certificates by display name.

Consumer roots must have critical name constraints covering only the stable
installation name and permitted local names/individual addresses, and a critical
CA constraint with path length zero. The receiving Mac adds SSL-only trust in the
person's login keychain. The certificate enforces the name boundary; the importer
does not add macOS's hostname `PolicyString`, which
[Chromium ignores when selecting trusted roots](https://chromium.googlesource.com/chromium/src/+/d32b6631bf49ee8adcc6750369ca853fb25be61a/net/cert/internal/trust_store_mac.cc#113).
This replaces the former remote-host-only OS rule with the certificate's permitted
scope, including localhost and loopback addresses, as on Windows. It does not add
system-wide trust or accept an unconstrained root. The helper still verifies the
actual server certificate for the exact selected hostname after import. Windows
uses the person's own root store and its native confirmation. Existing Windows
key-less identities and their replacement rules remain intact. POSIX leaf renewal
preserves the root and stable names. A replacement root needs a fresh verified
connection flow. Name or DHCP changes alone must not ask the person to install
another certificate.

The existing `GET /setup/connection` route serves the canonical, size-bounded
public connection offer without sign-in so nearby native setup can retrieve it
directly. It contains only the installation ID, stable HTTPS origin and public
root/server certificates. The `/api/consumer-connection` alias remains
authenticated; application and token APIs are unchanged. Both downloads retain
`no-store` caching, and the public route retains the host, Origin and cross-site
request checks. Missing, mismatched or invalid installation material is refused
without creating an identity or exposing private details.

The setup page shows the independent comparison code. Nearby retrieval is not
trust: the native receiver validates the offer, matches the selected installation,
origin and peer certificate, and requires the person's independent comparison
before the operating system's trust owner. The file chooser remains a fallback.
The Mac app and standalone Host Setup share this comparison flow, using the
included interpreter and canonical offer validator; a remote connection does not
install a local host. The full Mac app keeps the flow in Connection settings after
first launch. The public offer contains no private keys or sign-in tokens.
Windows has the same canonical validation/trust seam; native presentation is
being integrated. Signed helper downloads, saved connection ownership/Forget,
and real native browser acceptance remain pending. Unit tests of OS decisions
and a successful native build are not browser acceptance.

## Implementation status

The draft supplies build-time host assembly, unchanged desktop composition,
complete-payload validation, source-bound offline worker selection, and initial
POSIX setup. Setup records the exact bootstrap and stable launcher and enters
the ordinary CLI. The app generation owner supports sealed payload qualification,
promotion and rollback; the normal updater selects the platform archive and exact
manifest through the existing GitHub release/checksum channel. These mechanisms
are not yet delivered by released native installers or qualified on all targets.
Its prepared configuration uses
wildcard listeners plus localhost and a stable installation-name origin/certificate.
Prepared consumer hosts publish that stable name after HTTPS listeners attach,
refresh changing interface addresses and withdraw unavailable routes. Real
isolated multicast and HTTPS checks cover DHCP replacement, multiple interfaces,
loss of every interface and IPv6-only return with the same identity and certificate.
This does not establish browser trust or DNS across a tailnet. Setup refuses to
overwrite an existing nonconsumer host configuration.

Remaining delivery work, in order:

1. Finish actual Windows 11 setup acceptance. Windows x64 packaged Work first
   chat, service and public connection export passed the exact `8f930518d`
   retained-artifact replay `46222784551`. Defender quarantined that unsigned
   Setup.exe before execution in the Windows 11 attempt; no guest started and
   no protection was bypassed. Linux ARM64/x64, Mac ARM64/x64 and actual WSL Work
   first-chat checks also pass with external networking denied
   and synthetic loopback inference. These are actual packaged runtimes, not live
   provider or browser acceptance. Windows ARM64 remains an unqualified optional
   target, not a supported installer claim.
2. Complete Windows installed update/failure rollback, then release asset
   publication. Linux and Mac installed two-version updates and failure rollback
   pass; Linux systemd, Mac launchd and WSL distro-restart checks preserve the
   existing certificate. WSL's observed address did not change during its restart,
   so that check does not prove DHCP migration or unattended Windows startup.
   Payload dependencies do not imply enabled optional features: the manifest
   declares selected capabilities explicitly and qualification checks those.
3. Implement native host setup, browser trust and certificate renewal on all
   supported targets, including headless and WSL service lifecycle.
4. Complete known-host discovery presentation and native network-change/browser
   acceptance for the implemented Tailscale route/SNI renewal path. Source tests
   and a real TLS handshake using synthetic public roots do not qualify a real
   tailnet, OS certificate store, browser or changed-origin continuity.
5. Qualify full-client first run and package composition in the Mac/Windows owners;
   complete signing, distribution, update and uninstall journeys.

### Release asset handoff

`scripts/consumer_release_assets.py` assembles explicitly selected original host
ZIPs beside the original release wheel/sdist. Its bounded selection names the
exact source, version, targets, archive paths and both SHA256 digests. It exercises
the canonical extraction/inventory verifier and requires each payload's included
application wheel to match the original release wheel byte for byte. Rebuilding a
wheel from the same source is not a substitute for that input. The operation
preserves the original package qualification checksums and writes
`complete-hosts.json` only after every selected payload passes.

The canonical publisher rechecks that handoff and publishes the unchanged ZIPs
and manifest sidecars through its existing `SHA256SUMS` channel. Package smoke
continues to verify wheel/sdist; its report explicitly lists native assets it has
not tested. Selecting a complete Windows host also requires the original matching
packaged setup receipt and compiler inputs; the publisher refuses to pair it with
the earlier dependency-downloading setup. Native signing, installed journeys and
browser trust remain their own evidence. Windows setup and Mac outer setup
containers retain their native signing/verification owners.

The maintained producer handoff is `scripts/consumer_release_handoff.py`, called
by the existing `release.yml`. Its optional `consumer_selection` dispatch input
names original successful runs, full source commits and run attempts; it never
chooses a latest artifact or rebuilds a selected installer. GitHub repository,
workflow path, source, attempt, completion and unique unexpired artifact identity
are checked before download. The application wheel/sdist are reused from their
original producer and pass the normal release checks. The package receipt is
verified before any native files are added. Complete payloads must contain that
same original application wheel, not a fresh wheel from nominally the same source.

An update-only Mac payload may use an independently selected native producer
revision. The producer checkout supplies build tools and fixtures; the exact
application checkout and original release-preparation attempt supply the wheel,
host graph and worker declaration. The wheel declaration must match the committed
application bytes. Freeze and native jobs run the producer revision, retain both
source identities and input digests in `producer-inputs.json`, and carry
`application-run.json` with the original application's run and attempt. A separate
application never inherits the producer branch's profile overrides. Signing
reuses those exact frozen inputs and records the application, host producer and
signer independently. This does not rebuild Setup or authorize publication; all
selected native assets must enter the canonical checksum set before publication.

Before preparing the first consumer release, its source must explicitly declare
the complete supported platform set in the existing project configuration:

```toml
[tool.amplifier.release]
native_delivery = true
native_targets = ["linux-x86_64", "linux-aarch64", "darwin-x86_64", "darwin-aarch64", "windows-x86_64"]
```

This declaration is intentionally **not enabled in the current draft**. With it
enabled, a version push without the complete producer selection stops before
publication and explains how to resume. Build and qualify the native targets from
that exact merged application commit, then dispatch the same canonical release
workflow with `release_revision` and `consumer_selection`. The declaration is
also enforced inside the canonical publisher, so a nonempty selection missing a
required platform cannot fall back to the legacy asset set. Sources without the
declaration and without a selection retain the existing release behavior.
The native delivery targets above are separate from archive builder targets.
Windows ARM64 archives remain buildable, but cannot be declared or selected as
complete native delivery until their native setup adapter exists.

The bounded selection has this form (the example values are placeholders):

```json
{
  "schemaVersion": 1,
  "version": "1.2.3",
  "source": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "application": {"runId": "100", "source": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "attempt": 1},
  "hosts": [
    {"target": "linux-x86_64", "host": {"runId": "101", "source": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
    {"target": "windows-x86_64", "host": {"runId": "102", "source": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
    {"target": "darwin-aarch64", "host": {"runId": "103", "source": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
     "signedHost": {"runId": "104", "source": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
     "setup": {"runId": "105", "source": "cccccccccccccccccccccccccccccccccccccccc"}}
  ]
}
```

The application run owns `release-distributions` in Unified's normal release or
native host candidate workflow. Host runs use `consumer-host-candidates.yml`.
Each Mac target additionally selects the Mac owner's `signed-host-candidate.yml`
run and standalone `full-candidate.yml` run. Their original signed host, final
setup ZIP/DMG, Apple submission receipts and embedded host hashes are retained.
Apple submission hashes can precede stapling; they are preserved separately from
the final container hashes. Unsigned or mismatched Mac setup is refused. The
Windows complete-payload producer remains explicit about its current unsigned
status; this handoff does not manufacture Authenticode or installed acceptance.

Producer facts and native asset hashes extend the existing `complete-hosts.json`;
there is no additional release owner or publication ledger. Linux installers,
Mac setup containers and finite signing receipts join the ordinary checksum and
publication channel. The final publisher recheck accepts only the exact canonical
installer/receipt names and kinds for each selected target; receipt-listed extra
files cannot expand that set. A complete Windows selection skips the older online setup
job and uses its original packaged setup. Its original component graph still goes
through the same comparison with this release's qualified host/runtime sources;
an independently successful native build does not waive a source mismatch.
The Windows producer compiles a retained UTF-8/LF command source so checkout line
endings cannot change its compiler digest. The handoff preserves that private
input unchanged for the final selected-source verification, outside the public
download set. Earlier receipts retain their original source and byte semantics;
they are not rewritten to pass the newer verifier.
Current candidates must never be
appended to an already published version, including 0.134.2.

Explicit selection works without automatic cross-repository dispatch. Downloading
private Mac producer artifacts requires the configured
`CONSUMER_ARTIFACTS_READ_TOKEN` with read access to Actions artifacts in Unified
and the Mac client repository; the same-repository token remains the fallback.
This token is used only for artifact reads. Future automatic dispatch needs a
separately scoped GitHub App or equivalent authorization for the selected producer
workflows, plus their configured signing environments. This change creates no
credential and dispatches no producer. Mac signing secrets stay entirely in the
Mac signing environment; the canonical publisher receives only original outputs
and finite receipts.

Acceptance uses clean machines with PyPI and files.pythonhosted.org blocked:
install, first chat, host update, packaged capability update, failed-update
recovery, companion/client-only/host-only combinations and uninstall preserving
user data. Network acceptance changes DHCP leases and interfaces while work and
saved sends exist, disables Tailscale without losing localhost, exercises LAN and
reverse-proxy access, and verifies renewal in real browsers. Source tests and
synthetic packages are recorded separately from these end-user journeys.

### Windows complete-payload integration

The native setup producer accepts the same sealed `windows-x86_64` host archive
as standalone delivery (`windows_consumer_release.py build-packaged`). Its
version, exact source, archive digest and manifest digest are selected together.
The native setup embeds that selection and the small compiled command entry. A
full companion can place the original archive beside setup as `host.zip`; setup
verifies the same bytes and does not resolve or install packages from PyPI.

The complete payload lives unchanged at `host/`, with the stable command at
`bin/amplifier-unified.exe`. The existing native owner still handles private
files, HTTPS identity and trust, Task Scheduler, shell entries, Stop and
uninstall. First setup calls the consumer network owner before recording its
address, so the local HTTPS and stable LAN identity are selected together.
Earlier wheel-based Windows installations retain their existing layout.

Application updates still use the canonical generation pointer and readiness
checks. The existing launcher refresh transaction can replace an entire sealed
baseline, requalify its package graph, rebind the same app pointer, and restore
its prior payload and private receipts if qualification or readiness fails.
Every invocation into an immutable payload suppresses bytecode writes.

Portable tests cover whole-payload replacement, interrupted/failed qualification,
readiness rollback, changed receipts, archive tampering and old installations.
Native qualification compiles the setup and stable command and uses
`windows_packaged_host_native.py` against the real archive, installed package,
runtime preparation and scheduled host with external access blocked for its
private programs. That fixture deliberately does not claim Windows 11 setup UI,
browser interaction, user certificate consent, code signing or public release
acceptance. Those remain separate delivery requirements.
