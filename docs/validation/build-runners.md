# Warm build machines

GitHub Actions can dispatch the existing workflows to machines operated in Azure
or on a local network. Both use the same self-hosted runner software and workflow
routing. This is a deployment plan; this repository does not provision a runner
or change its routing merely by including this guide.

Start with one dedicated Ubuntu x64 build machine for accepted-source release
preparation. A practical starting size is **4–8 CPUs, 16 GiB RAM and 150–200 GiB
of fast SSD**, with no GPU. These are workload recommendations, not GitHub's
minimum requirements. Measure before adding capacity. Keep the existing hosted
route available as an explicit operational choice; a job with no matching owned
runner does not automatically fall back to a hosted machine.

## Azure and local choices

| Choice | What is required | Main tradeoff |
| --- | --- | --- |
| Dedicated Azure VM | Subscription, permitted region/VM size, an OS image, disk, outbound network access, and an owner for updates and cleanup | Predictable availability; running compute and storage are billed while idle |
| Dedicated local box | Reliable power/network, sleep disabled, fast storage, remote recovery and a separate build account/environment | Reuses hardware; availability and maintenance are ours |
| Disposable Azure VM pool | A prepared image, runner registration and replacement automation, and at least one ready VM | Clean job boundaries with warm tools; more lifecycle work than one VM |

[Azure standby pools](https://learn.microsoft.com/en-us/azure/virtual-machine-scale-sets/standby-pools-overview)
can keep VMs ready; they do not register or operate GitHub runners for us. A
running standby VM incurs compute charges. A stopped/deallocated VM needs time
to start. Kubernetes is unnecessary for the initial one-machine deployment.

[Managed DevOps Pools](https://learn.microsoft.com/en-us/azure/devops/managed-devops-pools/faq?view=azure-devops)
serve Azure Pipelines and are not a drop-in GitHub Actions pool. Azure also has
an [official Container Apps Jobs runner recipe](https://learn.microsoft.com/en-us/azure/container-apps/tutorial-ci-cd-runners-jobs?pivots=container-apps-jobs-self-hosted-ci-cd-github-actions&tabs=bash),
but its Linux container environment does not establish native systemd, Windows,
macOS or desktop-installer acceptance.

## Registration, access and job isolation

Registration needs repository or organization runner-management permission and
must comply with the organization's Actions policy. Ability to merge a PR does
not establish that permission. Use a dedicated runner group restricted to the
intended repositories and trusted workflow references. Labels select a machine;
they do not authorize a workflow. See [registration](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)
and [runner-group access](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access).

This is a public repository. Arbitrary pull-request code stays on GitHub-hosted
runners or genuinely disposable isolated machines. GitHub warns against letting
untrusted public PRs execute on persistent runners. An ephemeral/JIT registration
limits job assignment; it does not erase the machine afterward. Keep tools and
trusted download caches warm while recreating the job environment. Never give a
PR build access to a person's home, running chats, signing keys or trusted cache
writes. [GitHub's isolation guidance](https://docs.github.com/en/actions/reference/security/secure-use).

Preserve the [publication boundary](release-qualification.md#execution-and-identity):
build/test code has read-only repository access; the isolated publisher alone
receives write access. Running those jobs sequentially on the same persistent
machine is not isolation: earlier processes or files could survive into the
publisher. Keep publication hosted initially, or give it a separate clean job
environment whose state a build cannot modify. Do not merge token scopes to
avoid a runner queue.

## Tools, network and maintenance

- Prepare Python 3.13, Node 22/npm, uv, Git and the ordinary archive/build tools.
  Install repository dependencies from the existing locks. Use clean job source,
  output and test-home directories; a warm environment never substitutes for
  exact source and dependency verification.
- Allow outbound HTTPS on port 443 to GitHub/Actions, artifact and cache storage,
  and the package/source endpoints the workflow uses. No inbound connection from
  GitHub to the runner is required. SSH, RDP or Tailscale administration is separate.
  Keep certificate verification enabled. See [runner networking](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#communication).
- Keep download caches bounded and keyed by platform, tool versions and locks.
  Leave runner updates enabled, export logs, monitor free disk and refresh images.
  Measure queue, setup, verification and cleanup separately.
- Preserve build-image provenance. Hosted frontend proofs include image and tool
  identities; an owned image may correctly require fresh frontend checks. Do not
  invent hosted-image values to make a cached proof match.

## Native platforms

| Target | Additional machine requirements |
| --- | --- |
| Linux x64/ARM64 | Matching architecture and compatible system libraries. Real service/installer checks need their supported OS environment, not only a container |
| Windows x64/ARM64 | The supported Python/architecture, PowerShell, compiler/packaging tools and Defender. Windows Server can build, but consumer Setup acceptance needs a supported Windows client. ARM support must be qualified separately |
| macOS ARM64/Intel | Apple hardware or hosted Macs, Xcode tools and the signing/notarization setup. Ordinary Azure Linux/Windows VMs do not supply macOS qualification |

Desktop checks also need a usable signed-in test session and normal OS consent.
Some maintained Windows fixtures intentionally change accounts or security policy
and permit only disposable hosted environments. Do not run them on a kept box or
set environment flags to pretend it is a hosted runner. A replacement acceptance
environment needs its own explicit qualification.

See [GitHub runner platforms](https://docs.github.com/en/actions/reference/runners/self-hosted-runners),
[Apple's macOS virtualization guidance](https://developer.apple.com/documentation/virtualization/virtualize-macos-on-a-mac)
and [Windows UI testing considerations](https://learn.microsoft.com/en-us/azure/devops/pipelines/test/ui-testing-considerations?view=azure-devops).

## First deployment

Establish runner-management permission and the restricted group, prepare one
dedicated Linux image/machine, and select it for one accepted-source preparation
run. Compare artifact verification and actual timings with the hosted baseline
before changing the default route. Keep publishing and public-PR execution
isolated. Add Windows/Mac capacity only for a measured need.

Owned capacity avoids the shared hosted-machine queue for jobs assigned to it.
Busy/offline runners, workflow concurrency, job dependencies, approvals and GitHub
dispatch can still cause waits. Neither a warm cache nor a self-hosted label
promises zero queue time. [GitHub routing rules](https://docs.github.com/en/actions/reference/runners/self-hosted-runners#routing-precedence-for-self-hosted-runners).
