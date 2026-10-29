# Sandbox Execution Options for AI Coding Agents (researched Aug 2026)

Context: WorkOrders pinned to base commits of `decentraland/unity-explorer`;
agents should execute them in sandboxes within release/deploy pipelines.
Constraints: heavy Nix flake usage, mostly-macOS team (the host already runs a
strict seatbelt sandbox — nested `sandbox-exec` is a known failure mode),
Phoenix control plane, self-hosted preferred, deny-by-default egress, per-step
secrets.

## 1. E2B — managed ephemeral Firecracker sandboxes

- Isolation: Firecracker microVMs on E2B's cloud (their infra repo is the
  production stack). Each sandbox is a full VM with an `envd` control daemon;
  SDK talks over authenticated APIs ("secured access" default since SDK v2,
  `X-Access-Token` per sandbox). Pause/resume/fork/snapshot of full memory.
- Egress: first-class. `allow_internet_access=False` for full block, or
  `network.deny_out`/`allow_out` with CIDRs and domain allowlists (domains
  only in allow list; pair with deny-all). Rules updatable on a running
  sandbox (`Update sandbox network`). DSCP marking of egress.
  https://docs.e2b.dev/network/internet-access.md ,
  https://docs.e2b.dev/api-reference/sandboxes/update-sandbox-network.md
- Secrets: env vars per sandbox + workload identity — short-lived identity
  tokens instead of long-lived secrets
  (https://docs.e2b.dev/sandbox/workload-identity.md).
- Artifacts: filesystem download APIs, pre-signed URLs, volumes (team-level
  persistent storage), cloud-bucket mounts, git (`sandbox.git`
  clone/branch/push). https://docs.e2b.dev/filesystem/download.md ,
  https://docs.e2b.dev/volumes.md
- macOS: client-side only; execution is always Linux in E2B's cloud or your VPC.
- Self-host: (a) BYOC — enterprise-only, AWS/GCP, cluster in your VPC via
  Terraform, control plane stays with E2B (https://docs.e2b.dev/byoc.md); (b)
  `e2b-dev/infra` is Apache-2.0 and actively maintained (pushed Aug 2026) —
  the full orchestrator/edge/envd stack, but a serious ops undertaking
  (Nomad/Terraform, bare-metal-ish Linux with KVM; not a laptop deployment).
  https://github.com/e2b-dev/infra
- Cost (Aug 2026): per-second on allocated vCPU/RAM. vCPU $0.000014/s
  (≈$0.0504/hr), RAM $0.0000045/GiB-s (≈$0.0162/GiB-hr). Default 2 vCPU + 512
  MiB ≈ $0.109/hr. Hobby $0/mo ($100 one-time credit, 1 hr max runtime, 20
  concurrent); Pro $150/mo (24 hr runtime, 100–1,100 concurrent).
  https://docs.e2b.dev/billing.md ,
  https://docs.e2b.dev/faq/calculate-sandbox-price.md
- Publishes recipes for running Claude Code / Codex / Devin inside E2B
  sandboxes (https://docs.e2b.dev/use-cases/coding-agents.md) — run the agent
  CLI inside the Linux VM instead of fighting macOS seatbelt nesting.

## 2. Daytona — agent sandboxes (open-source repo abandoned)

- Isolation: container sandboxes (dedicated namespaces, cgroup hard limits,
  root inside) plus VM sandbox classes (Linux VM & Windows, full kernel
  boundary, pause/resume/fork/hot-snapshot) and GPU sandboxes. ~90ms cold
  start for containers. https://www.daytona.io/docs/en/isolation.md
- Egress: per-sandbox firewall; tier-based defaults; three mutually exclusive
  lockdowns: `network_block_all=True`, CIDR `network_allow_list`, or
  `domain_allow_list` (wildcards). "Essential services" (package registries)
  stay reachable on all tiers — not true deny-all. Outbound proxy option.
  https://www.daytona.io/docs/en/network-limits.md
- Secrets: the most interesting design here — org-scoped secrets injected as
  opaque placeholder tokens; an outbound HTTPS proxy substitutes the real
  value only in request headers and only for allowlisted destination hosts.
  Plaintext never exists inside the sandbox; responses scrubbed too. Limits:
  headers-only, no bodies/query params, breaks on Basic-Auth encoding.
  https://www.daytona.io/docs/en/secrets.md
- Artifacts: filesystem APIs, volumes, snapshots, forks; OCI-image templates.
- macOS: cloud service; no local runtime.
- Self-host: the OSS repo (daytonaio/daytona, AGPL-era) is no longer
  maintained — as of June 2026 core development moved to a private codebase.
  Forking the last public release (v0.190.0) is unsupported; self-hosting is
  a dead end. https://github.com/daytonaio/daytona
- Cost: pay-as-you-go per reserved vCPU/RAM/disk by lifecycle state (stopped
  = disk only); tier-based quotas. https://www.daytona.io/docs/en/billing.md

## 3. OpenHands — runtime architecture

- Isolation: client-server "Action Executor". The backend builds an "OH
  runtime image" layered on your base Docker image containing the runtime
  client; the agent loop runs outside, sending Actions over REST/EventStream
  to the executor inside the container (bash, Jupyter, browser plugins).
  Isolation = whatever the container gives (Docker default; Apptainer rootless
  for HPC; API-based sandbox = their hosted runtime; SDK supports a remote
  agent-server on any host). An agent framework with pluggable workspaces, not
  an isolation technology — `DockerWorkspace` can point at any Docker daemon,
  including one inside a stronger boundary.
  https://docs.all-hands.dev/usage/architecture/runtime ,
  https://docs.openhands.dev/sdk/guides/agent-server/docker-sandbox.md ,
  https://docs.openhands.dev/sdk/guides/agent-server/apptainer-sandbox.md
- Egress: none built-in beyond Docker network config (docker network, host
  firewall, or a VM with egress rules).
- Secrets: env vars into the container; no proxy-substitution or scoping.
- Artifacts: workspace dir is a mounted volume / API file ops; git push from
  inside.
- macOS: works via Docker Desktop / Colima / OrbStack — containers already run
  in a Linux VM on Mac, sidestepping seatbelt nesting.
- Cost: free/MIT; you pay for compute. OpenHands Cloud is the paid hosted option.

## 4. Modal & Fly Machines as sandbox substrates

Modal Sandboxes
- Isolation: gVisor containers on Modal's fleet, defined at runtime, "secure
  containers for executing untrusted user or agent code"; no inbound by
  default. https://modal.com/docs/guide/sandbox
- Egress: `block_network=True`, `outbound_cidr_allowlist`,
  `outbound_domain_allowlist` (beta, TLS/443 only); CIDR + domain combine
  additively. https://modal.com/docs/guide/sandbox-networking
- Secrets: Modal Secrets objects injected as env, scoped per sandbox creation
  — good per-step granularity with one short-lived sandbox per step.
- Artifacts: Volumes, NFS, `sb.open()` file API, image snapshots, memory
  snapshots.
- macOS: client-only. No self-host.
- Cost: per-second; CPU ≈ $0.0000131/core-s (≈$0.047/core-hr), RAM ≈
  $0.00000222/GiB-s (≈$0.008/GiB-hr); $30/mo free credit on starter.
  https://modal.com/pricing

Fly Machines
- Isolation: Firecracker microVMs (hardware virtualization), boot ~300ms,
  REST API lifecycle; stronger boundary than gVisor.
  https://fly.io/docs/machines/ ,
  https://fly.io/docs/machines/guides-examples/functions-with-machines/
- Egress: no per-machine deny-by-default knob; org-private 6PN networks +
  `network` field isolation per app ("one app per customer") and DIY
  iptables/nftables inside the VM or an egress proxy machine. Weaker than
  Modal/E2B.
- Secrets: app-level secrets (env at boot); tokens per machine via Fly
  tokens; not per-request scoping.
- Artifacts: volumes ($0.15/GB-mo), S3-compatible Tigris, or push out.
- macOS: client-only. No self-host (Firecracker itself is OSS).
- Cost: e.g. shared-1x-256MB ≈ $0.0028/hr; pay-per-second while started,
  rootfs $0.15/GB. https://fly.io/docs/about/pricing/

## 5. Nix + containers/microVMs — reproducible self-hosted sandboxes

- microvm.nix (https://github.com/microvm-nix/microvm.nix, handbook
  https://microvm-nix.github.io/microvm.nix/): MicroVMs declared as
  `nixosConfigurations` in a flake; 8 hypervisors (qemu, cloud-hypervisor,
  firecracker, crosvm, kvmtool, stratovirt, alioth, vfkit on macOS).
  Read-only root with prepopulated or host-shared `/nix/store`, writable
  overlay, virtiofs/9p shares, tap networking. vfkit mode (Apple
  Virtualization.framework) has no tap/bridge networking (user-mode only),
  limiting host-enforced egress filtering on Mac.
  - Isolation: hardware VM (KVM on Linux, Virtualization.framework on macOS);
    strongest boundary here with firecracker/cloud-hypervisor.
  - Egress: on Linux, tap + nftables gives exact deny-by-default per-VM rules
    (or route all VM traffic through a filtering proxy VM). On macOS/vfkit:
    force the VM through a host-side HTTP(S) proxy, or PF rules on the NAT
    interface (coarser).
  - Reproducibility: VM contents are a Nix closure; pin flake inputs + repo
    commit and the sandbox is bit-for-bit rebuildable. Nothing else here
    offers that.
- Apple `container` (https://github.com/apple/container): OCI-compatible,
  each Linux container in its own lightweight VM on Apple silicon; requires
  macOS 26; Swift/Containerization framework. Sub-second boot, VM-per-
  container (better than Docker Desktop's shared VM). vmnet NAT; no per-
  container egress allowlists yet — pair with PF or a proxy. Pre-1.0,
  breaking changes between minors. Candidate local substrate on team Macs.
- Firecracker directly: Linux/KVM only, never macOS. On Linux machines,
  firecracker (raw, via microvm.nix, or Cloud Hypervisor) is the gold
  standard; jailer gives cgroup/chroot/seccomp confinement of the VMM.
- Plain OCI containers via Nix: `dockerTools`/`nix2container` build images
  from the same flake; run under Docker/Podman on Linux or Colima/Apple
  container on macOS. Weaker boundary than VMs (shared kernel on Linux; on
  macOS the Linux VM boundary comes free).
- Secrets: DIY — inject per step via virtiofs mount/vsock/cloud-init at boot,
  remove between steps; or copy Daytona's placeholder-substituting egress
  proxy (e.g. mitmproxy). sops-nix/agenix at rest.
- Artifacts: virtiofs shared dir, or the VM pushes to object storage/git;
  snapshot block devices.
- Cost: hardware you already own; zero marginal cost.

## How current agent products describe their own sandboxing

- Claude Code: sandboxed Bash tool — OS-enforced filesystem+network isolation
  for every Bash command and child process. macOS uses Seatbelt; Linux/WSL2
  bubblewrap + optional seccomp filter; native Windows unsupported. Configure
  allowed paths and network domains; unsandboxable commands fall back to
  permission prompts; `sandbox.failIfUnavailable` makes a missing sandbox a
  hard failure; enforceable org-wide via managed settings. This Seatbelt usage
  is why running Claude Code inside another seatbelt profile breaks — nested
  sandbox-exec is unsupported on macOS.
  https://code.claude.com/docs/en/sandboxing
- Codex (OpenAI): sandbox mode + approval policy. CLI/IDE: OS-level
  enforcement (Seatbelt on macOS, Landlock/seccomp on Linux), default
  `workspace-write` with network off by default; optional `network_proxy`
  constrains enabled network to domain allow/deny rules. Codex cloud:
  isolated OpenAI-managed containers, two-phase runtime — networked setup
  installs deps, then the agent phase runs offline by default; cloud secrets
  exist only during setup. https://learn.chatgpt.com/docs/agent-approvals-security
- Devin (Cognition): cloud Devin runs each session in its own isolated VM/
  workspace (enterprise: VPC/"Assured" deployments, CMK encryption). Devin CLI
  `--sandbox` adds OS-level isolation — writable paths derived from granted
  `Write()` scopes, deny-listed paths hidden entirely, fail-closed (refuses to
  start without sandboxing tools; Linux requires bubblewrap+socat; Windows
  unsupported), plus (unstable) domain-level network filtering through a
  managed loopback proxy. https://docs.devin.ai/cli/sandbox.md

## Recommendation

Target: reproducible sandboxes pinned by Nix flake + repo commit,
deny-by-default egress, per-step secrets, mostly-macOS + some-Linux,
self-hosted preferred.

Primary: self-hosted Nix microVMs on the Linux box(es); Macs are control-plane
clients.

1. Linux machines are the execution substrate, not the Macs. Every managed
   vendor and every serious isolation stack (Firecracker, KVM, bubblewrap) is
   Linux-first, and nested sandboxing on macOS actively breaks agent CLIs.
   Phoenix on the Mac stays the control plane; WorkOrder execution is
   dispatched over the network to a Linux runner.
2. microvm.nix + cloud-hypervisor or firecracker: one flake defines the guest
   NixOS with (a) the unity-explorer dev shell closure pinned to the
   WorkOrder's base commit, (b) read-only `/nix/store`, (c) a writable overlay
   per run. Sandbox identity = `(flake.lock hash, repo commit)` — reproducible
   and cacheable.
3. Deny-by-default egress on the host: each microVM gets a tap into a bridge
   with nftables default-drop; allow only the Nix binary cache, GitHub (pinned
   repo), and the LLM API endpoint — ideally via a MITM/CONNECT proxy VM for
   domain-level allowlists and full egress logs. Beats every managed egress
   story because you own the ruleset.
4. Per-step secrets: never baked into the VM. Inject at step boundary over
   vsock/virtiofs (mount, use, unmount), and use Daytona's placeholder-
   substitution pattern in the egress proxy for anything reaching an external
   API — plaintext never enters the guest.
5. On the Macs, local/dev-grade runs only: Apple `container` (macOS 26,
   VM-per-container, OCI images from the same flake via nix2container) or
   microvm.nix's vfkit target. Mac-local egress control is coarser (PF/proxy,
   no tap); treat Mac runs as trusted-tier and route untrusted work to the
   Linux runner. Agent CLIs (claude/codex) run inside the Linux guest, so
   their Seatbelt/Landlock sandboxing engages cleanly (Landlock in the VM) or
   is unnecessary — no sandbox-exec nesting failures.
6. Managed fallback / burst capacity: E2B. Best managed fit: Firecracker
   isolation, real deny-all + domain allowlist egress mutable at runtime,
   workload identity for short-lived creds, pause/fork/snapshot, Apache-2.0
   infra you could eventually self-host, documented Claude Code/Codex recipes.
   ~$0.11/hr for a default sandbox. Avoid Daytona for self-host (OSS abandoned
   June 2026); Modal/Fly only if already invested (Modal = best managed egress
   after E2B but gVisor + no self-host; Fly = great Firecracker substrate but
   weak managed egress).
7. Agent framework layer: OpenHands' SDK (workspace abstraction,
   Apptainer/Docker/remote agent-server) is worth borrowing or adopting —
   point its agent-server at the microVM guests for the action/observation
   loop without giving up the isolation layer.

TL;DR stack: Phoenix (Mac) → dispatch → Linux runner → microvm.nix
Firecracker/cloud-hypervisor guest built from `flake.lock +
unity-explorer@commit` → nftables/proxy deny-by-default egress with
placeholder-substituting secret proxy → artifacts out via virtiofs/object
storage. E2B as the managed escape hatch.
