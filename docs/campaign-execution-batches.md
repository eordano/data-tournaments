# Executing the remaining ranked campaign work

Schema version 7 permits another bounded run while an earlier run awaits
review. A new run selects ranked items absent from all earlier selections for
the same campaign/domain. Retries retain their immutable original selection;
creating a new run does not retry exhausted work. Only one run may remain in
an active generation/dispatch/validation state per campaign.

For project-flow runs, the scheduler uses the actual PR completion condition
when deciding whether a review-pending run has work to do. Legacy human-routing
records alone cannot monopolize the scheduler. Queued corrected lanes remain
eligible and execute in their original priority order.

A corrected lane may use `investigate_first=True` with an empty write scope
when a generated fix has no established reproduction or owning repository.
The original selected work order remains unchanged. The new lane records the
original type, the operator's evidence, and the investigation-first choice.
Findings require review and do not satisfy the original fix request.

## Unity campaign recovery, 2026-09-18 UTC

Campaign: `unity-explorer-github-issues-20260909-20260916`.

- Run 1 retains the original ten selected items and all execution history.
- Run 2 binds ranks 11–20 to lanes 27–36.
- Run 3 binds ranks 21–29 to lanes 37–45.
- Four reports remain outside execution pending two human priority comparisons.
- Previous 60-turn failures were not retried.
- Every lane rechecks issue state through the Forge mirror before starting.
- Native clients support authenticated Rig/MCP control, but scene entry on the
  qualified build currently fails in `RenderGroundSystem.GetTerrainBounds`.
  That shared environment failure must not be reported as reproduction of an
  unrelated issue.

The existing `ready_for_approval` run status also hosts corrected execution
lanes. Consult lane states and their trajectories to distinguish queued/running
work from findings or candidates awaiting review. This status does not mean
that every selected item is complete.

Validation: all 103 automation/lane tests passed after the batch and scheduler
changes. Live execution of rank 11 (#10099) started after a successful Forge
status recheck. This records scheduling evidence, not completion of the batch.

Deployment: the live UI and worker use the verified immutable runtime. The orchestrator host's
next-boot generation also includes schema v7 and these fixes. That generation
retains nixpkgs `ef34387ddd751e1ab8857adf4676492d32eb24ec`, the previously deployed
revision, via command-line input overrides; the repository lock file is
unchanged. Building the newer lock failed on the unrelated Playwright 1.63.0
source hash in the fetch-proxy VM. No source hash was changed to bypass it.

Confirmed model-service HTTP 503 failures have a separate durable retry budget:
three delayed retries after 60, 120, and 240 seconds. The append-only provider
retry ledger retains each diagnostic and deadline. This applies only to the
bridge's exhausted API-call diagnostic, not arbitrary issue/tool output,
empty diffs, authentication errors, or 60-turn exhaustion. A lane in backoff
does not prevent another queued lane from running.

### Source-review repair gates

For the latest authored lane, a canonical `needs-changes` review of its current
validated commit opens a `source-review-gate`. The gate records the review ID,
reviewer identity, source commit and content-addressed rationale. It has no
compiler execution, test execution or test counts. A terminal `reject` does not
request an automatic repair. Superseded, dropped and non-validated candidates
are not enrolled by this reconciliation.

The worker consumes this gate through the bounded repair queue, preserving the
original work order, write scope, priority comparisons and branch. The agent
receives the review as untrusted evidence, and checks upstream status before
editing. A newly authored commit needs its own native checks and review; passing
compilation does not establish behavioral acceptance. Each review opens at most
one gate. A previous compile-passing repair does not suppress a later change request on
its resulting commit. Refuted/exhausted dispositions and the total attempt limit
still apply. Review-pending lanes wake otherwise paused review-ready batches.

### Blocked batches and retry admission

Blocked batches retain independent errors without occupying the campaign's
single active-batch slot. A review-ready batch can therefore record a failure
even while another batch is blocked. Retry requests remain durable and queued
while another batch owns that slot. The worker checks slot availability when
claiming a request and again inside the transaction that applies it. A request
claimed just before the slot is occupied remains claimed and can be consumed
later; it is neither discarded nor applied concurrently.

### Repeated parent-source reads

The model context compactor recognizes the read-only pipeline
`cd ABSOLUTE_PATH && git show REV:FILE | grep -n PATTERN -B N -A N`
with an optional `head -N`. Increasing the context window does not retain a
second copy when the same source and pattern return identical successful output.
The first response, substantive assistant text, errors and truncated responses
remain visible. Other tool actions invalidate the cache. Shell substitutions,
redirections and additional commands are not eligible. Audit transcripts retain
all original exchanges; compaction changes only the request sent to the model.

An explicit blocked-batch retry also requeues the latest failed corrected-scope
execution for each selected original report when it has no candidate branch.
It retains the same execution, lane, work order, scope, and priority judgment
identities. The prior failure activity stays in history; a new retry activity
links the request and the prior diagnostic hash. The retry event lists the
execution IDs requeued. Queue changes and retry application commit atomically.
Superseded executions, dropped reports, excluded work, and existing candidates
are not reauthored by this path. Existing candidates retain their bounded repair
flow. A retry is neither a verified fix nor positive training evidence.

Each requeued authoring attempt uses a branch suffixed with its applied retry
request ID. This permits a changed harness runtime without rewriting the prior
immutable author contract. A registered candidate whose execution binding is
missing requires reconciliation instead of another authoring attempt.

### Collect completed native checks before starting repairs

Each Unity validation pass first records finished Windows and macOS checks for
selected candidates at their current head and pinned environment. Missing,
running, blocked, stale-head and mismatched-environment jobs are not collected by
this step. A recorded validation is not recorded again. Failed checks enter the
existing bounded repair queue; passed compiler checks still require behavioral
verification and source review. This collection runs before claiming another
repair, so a long repair does not hide previously completed check results. It
does not preempt a running agent or change tournament standings.

A queued repair in command/infrastructure backoff, awaiting draft compiler
feedback, or out of worker claims does not prevent another queued candidate from
running. The scheduler keeps the original queue order among runnable repairs and
never skips a live repair lease. It reports the run as exhausted only when no
runnable or temporarily delayed repair remains; each candidate retains its own
attempt history and budget.

### Shared production evidence-store permissions

Production CAS directories under `/var/lib/data-tournaments/cas/sha256` use the
`data-tournaments-db` group and mode `2770`; content files remain immutable
`0444`. Administrative scripts that write evidence must use `umask 0007` before
creating directories, preferably running as the service account. A root-created
`2755` shard inherits the correct group but prevents the worker from adding its
next log. Do not recursively make artifact files writable to repair this error.

If validation fails while storing its log, preserve the candidate head and native
job results. Restore the directory's group write permission, record the recovery,
and retry validation of that same candidate after acquiring the run lock. Do not
re-author the work order or count the permission repair as a successful bug fix.

Git writes to `/var/lib/data-tournaments-worker/unity-repo` must run as
`data-tournaments-worker`, including baseline-fixture `write-tree`,
`commit-tree`, and `update-ref` operations. A root `safe.directory` override only
permits access; it does not preserve worker ownership. Root-created object shard
directories can later break an unrelated agent's draft checkpoint. Restore only
the affected directories to the worker owner/group, verify directory writes as
that worker, and retain Git object contents and candidate commits unchanged.
