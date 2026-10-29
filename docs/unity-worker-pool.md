# Unity worker pool

The `unity-explorer` pool registers native Unity hosts separately from the SDK
microVM worker. Coding runs on the orchestrator host; native editor checks
belong on Windows/macOS. Registration and SSH reachability do not mean a host
has passed a build or is safe to dispatch to.

The administrator-owned manifest is `configs/unity-workers.json`. The initial
members are the Windows worker (Windows, D3D11/Vulkan) and the macOS worker (macOS, Metal), with a target
capacity of one Unity job per machine. Add future hosts to this manifest with an
appropriate transport adapter. Do not add SSH keys or passwords to the manifest.

`bin/unity_pool.py` collects checkout SHA, local change count, required Unity
version, installed matching editor, lane lock, running editor count and missing
Git LFS assets. The manifest requires Unity 6000.5.9f1 and the GitHub upstream;
checkout revisions must agree across reachable workers. It uses
the existing Lore/One rig transports and does not copy repositories, reset
branches, discard local changes or start Unity. Only the controller reads the
existing SSH credentials; neither the browser nor coding agents receive them.

Nix option `services.data-tournaments.unityPool.enable` installs a two-minute
readiness timer. The project page reads its report; observations older than five
minutes are stale. An unreachable host does not hide the other pool members.

## Execution admission

`unityPool.executionEnable` connects campaign validation to a durable native
compiler queue. The explicit `unity-native-v1` contract pins the source SHA,
Unity version and adapter digest. Unity campaigns use a separate checkout on the orchestrator host
and its existing coding agent; Windows and macOS compile gates execute
on the pool. SDK campaigns retain their existing microVM checks.

The credential-owning executor leases one job per host, transfers only the
candidate Git bundle, runs the fixed compiler harness and records the exact
commit, exit status, logs and cleanup receipt. Jobs survive controller restarts.
Compiler diagnostics fail validation; infrastructure problems block it. Both
platforms must pass. The project page exposes job status and live log tails.
Readiness requires a recent executor heartbeat, not only successful SSH.

Native checks use the existing Unity package caches and host environment. They
are not isolated microVM checks or proof of gameplay correctness, and do not run
a full IL2CPP player build for every candidate. A new uncached private package
revision needs authorized dependency preparation before unattended validation.

The initial September 17 inspection found 13 local changes on the Windows worker and 23 on the macOS worker.
Both have their checkout's matching editor and no active Unity editor or lane
lock. The operator selected existing checkouts once clean. This is encoded as
`checkout_policy: existing-clean-only`; creating replacements, resetting or
stashing those changes is not part of worker admission. Coding stays on the orchestrator host
(the manifest's `agent_location`). The checkouts were subsequently cleaned and their package access and pinned
player builds verified. Native dispatch now enforces exclusive host leases and
records exact-commit compiler evidence.


Both existing checkouts were subsequently backed up and cleaned at the operator's
request. Readiness confirmed zero local changes and unchanged commits. Recovery
references and verification are recorded in
the cleanup report (operator run report, not published).

## Private package authentication

Private Unity package repositories are resolved with the operator's own
hardware-backed GitHub SSH identity, forwarded for the duration of package
resolution only; do not install a private key or token on a Unity host.

The rig transport normally sets `IdentityAgent=none`. For this explicitly
authorized operation, replace that option with the source agent socket and
enable agent forwarding on a fresh rig connection. Keep the rig's existing
host authentication key. A separate temporary GitHub SSH configuration selects
the operator's public identity with `IdentitiesOnly yes`, uses the already trusted
GitHub host keys, and defines a dedicated host alias for `git@github.com`.

Scope Git's URL rewrites to the private package repository only, mapping
both its HTTPS and SCP-style URLs to `ssh://git@<alias>/…`, through the child
process's `GIT_CONFIG_COUNT` environment. This overrides the existing generic
HTTPS rewrite without changing global Git configuration or project manifests.
Use `GIT_SSH_COMMAND` to select the temporary SSH configuration.

On macOS, put temporary SSH control sockets in a short, private directory under
`/tmp`: the default temporary directory can exceed Unix socket path limits.
Close the GitHub control connection and remove the temporary configuration
before ending the agent-forwarding session. The key may require a physical
touch; this is attended dependency preparation, not an unattended credential
for the campaign worker. Retain Unity's resolved package cache for subsequent
checks at the same pinned dependency revisions.


## Build input checks

Resolve the requested GitHub branch once and record its full commit SHA for all
hosts. Under the exclusive lane lock, verify that SHA and a clean checkout, then
check `ProjectSettings/ProjectVersion.txt` against the selected editor. The
current pool requirement is `6000.5.9f1`. Preserve local changes with a named,
pinned backup before any operator-authorized source switch.

Run `git lfs ls-files` before starting Unity. A `-` after the object ID means the
working file is still a pointer; an apparently successful `git lfs pull` does
not prove hydration. The macOS worker has `lfs.fetchexclude=*`, which previously left a
native dylib and UI images unexpanded. Fetch only required missing paths using
`git lfs pull --include=<comma-separated-paths> --exclude=`. Keep the global
exclusion unchanged. Verify the resulting bytes against each pointer's SHA-256.
The discovery probe excludes only the other platform's explicit
`/Libraries/Mac/` or `/Libraries/Windows/` directory; shared assets remain required.
A failed or absent LFS inspection blocks readiness.

Prepare all pinned private package revisions before the expensive player build.
On Windows, update the existing authorized local package mirror with a bundle
excluding its existing base objects, verify its prerequisites, and verify the
required commits with `git cat-file`. Do not send a whole repository or copy
credentials when the existing cache only lacks a few commits.

Require both a successful Unity BuildReport and zero process exit status, then
inspect the produced executable architecture and IL2CPP assembly. A partially
created `.app` or `.exe` is not success. Preserve build-generated checkout
changes separately from the original local work, remove the temporary harness,
and release the lane lock. These checks establish manual player-build evidence; automated campaign
compiler checks are a separate gate and do not replace runtime tests.

## Behavioral regression evidence

The native queue currently runs compiler gates only. A compiler pass does not
establish that a reported defect is repaired.

`bin.unity_regression.compare` compares NUnit XML from a baseline and a candidate.
The caller supplies exact regression test full names and expected baseline
assertion text. The comparator requires the intended assertion failure before the
fix, the same test identities afterward, a passing candidate run and no skipped or
failing candidate cases. Missing tests, infrastructure errors and suite failures
are not successful regressions.

This comparator alone is not a native test runner or a campaign success gate.
Before using its result for promotion, the executor must bind both XML digests to
trusted worker receipts, the exact base/head commits and identical regression test
code. Independent authoring provenance and code review remain separate requirements.

The native executor's operator-only `launch(..., test_filter=...)` path runs a
single EditMode namespace/class/method filter. The filter accepts identifier
characters and dots only; callers cannot inject Unity arguments or commands.
It uses the same lease, pinned editor, source checkout, timeout and cleanup as
the compiler runner. No compiler harness is installed in test mode.

`collect_test_evidence` retrieves XML only after the terminal receipt exists,
verifies its digest and binds it to the requested worker, base/head, tested commit,
editor, filter and completed checkout cleanup. Test receipts remain separate from
compiler results: collecting XML is not a regression approval and cannot satisfy
a compiler queue job. The automatic queue still schedules compiler checks only;
paired baseline/candidate test scheduling and test-code identity checks remain
required before behavioral outcomes can affect campaign or training success.

`unity_regression.baseline_test_tree` builds a tests-only baseline tree using a
private Git index. It accepts explicit C# paths beneath `Tests`, verifies exact
commit ancestry, leaves production code at the base revision and proves selected
test files match the candidate byte-for-byte. Its manifest records file and patch
digests. It does not touch the normal index or working tree, create a fix, or mark
a regression successful. Persist the returned tree as a verification-only commit
before bundling it for a native runner; retain its distinction from the original
base and candidate commits in the run manifest.

`unity_regression.record_native_pair` records the paired gate in the existing
immutable branch-validation ledger. It verifies both receipt/XML bindings, the
same worker and filter, the current candidate head, and the exact tests-only
baseline tree before recording a verdict. The CAS log includes native regression
diagnostics and references both XML objects. A failed proof can enter the existing
bounded agent repair loop; a successful proof still requires review and the full
work-order acceptance criteria. Call this through trusted native evidence collection,
not directly from agent-supplied receipts.

After recording a failure, check the campaign worker before starting another
repair: the normal scheduler may already own the run. Never remove immutable
validation history or bypass the run lock to force a duplicate attempt.
