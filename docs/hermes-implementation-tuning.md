# Hermes implementation trials

Measure distinct selected work orders with a nonempty candidate patch, not successful
agent exits, investigations, compilation receipts, or the number of retries. Keep the
original campaign denominator, including closed/dropped items, so exclusions cannot
inflate the result. Count both legacy dispatches and corrected lane executions.
For the Unity September 9–16 campaign, the starting result was 3/33 (9.1%).
Publication still requires review and behavioral regression evidence for the exact
candidate commit; a generated changeset is not a verified fix.

The September 20 trial uses the existing 180-turn/7,200-second limits, the original
selected issue and pinned repository, and unchanged Forge/Rig isolation. It adds:

- A read → implement → verify prompt, with bounded discovery and explicit permission
  to leave grounded source/test changes pending external Unity verification.
- Only `terminal,file,todo` toolsets. Approved Forge and client APIs remain available
  through the trusted terminal helpers; unrelated tool schemas are omitted.
- Supervisor recognition of Hermes's alternating unchanged-result cycle warning,
  in addition to identical-call and repeated-failure warnings. Diagnostic text must
  match a complete line; quoted or embedded copies do not trigger termination.

The first live trial also enables Qwen reasoning in its temporary local relay while
preserving Hermes's explicit reasoning-off recovery. This is a combined experiment,
not evidence that any individual change causes an improvement. Record the source,
model, execution IDs, actual patch, checks, duration, and outcome before promotion.

## Why not pass `/goal` as the query?

The installed Hermes 0.21.3 interactive CLI implements `/goal` continuations, but the
campaign uses `chat --query ... --oneshot`. Its single-query path calls the agent
conversation directly. The separate Kanban goal loop requires a Kanban task and
worker state. Pasting `/goal` into the campaign query does not enable that loop.
Do not add a second scheduler, reset turn budgets, or accept an auxiliary model's
completion claim in place of the host's existing patch and validation gates.

## Read-only measurement

Bind `:campaign_id` to the campaign being measured. This includes the legacy
`work_dispatch` path; querying corrected executions alone misses older candidates.
Inspect the retained patch before describing a generated changeset as useful.

```sql
WITH selected AS (
  SELECT DISTINCT s.item_id
  FROM campaign_automation_selection s
  JOIN campaign_automation_run r ON r.id = s.run_id
  WHERE r.campaign_id = :campaign_id
), candidates AS (
  SELECT e.origin_item_id AS item_id, e.fix_branch_id
  FROM campaign_lane_execution e
  JOIN campaign_automation_run r ON r.id = e.run_id
  WHERE r.campaign_id = :campaign_id
  UNION
  SELECT d.item_id, d.fix_branch_id
  FROM work_dispatch d JOIN selected s ON s.item_id = d.item_id
)
SELECT (SELECT count(*) FROM selected) AS selected_work_orders,
       count(DISTINCT c.item_id) AS work_orders_with_changesets
FROM candidates c
JOIN selected s ON s.item_id = c.item_id
JOIN fix_branch f ON f.id = c.fix_branch_id
WHERE f.head_sha <> f.base_sha AND length(f.patch_digest) = 64;
```

## Observed result

Three authoring trials on issue #10079 produced one new candidate: distinct
changeset coverage rose from 3/33 to 4/33 (12.1%). Explicit reasoning-on stalled;
the direct trial stopped on repeated wrong-directory searches; supplying verified
type-definition paths produced a patch in 21 API calls. This is a combined,
single-issue experiment, not a statistically established improvement.

Both native Unity compile jobs rejected that patch for four invalid TextureData
member accesses. Exact-head review also identified broken test setup and a null
handling regression. A subsequent repair still had the original compiler errors
after 60 calls and was stopped at 68 calls. The original candidate remains retained
for review; no new verified fix or pull request resulted.

The live worker retains focused coding tools, filename discovery guidance, cycle
detection, and exact-head review/compiler feedback. The final prompt refinement
asks repairs to correct compiler failures before expanding test setup; it is tested
but awaits deployment and a live trial. Keep the original completion gates:
compilation is necessary, behavioral regression evidence and review are still
required. Normal campaign worker and relay were restored after the experiments.


## Final artifact audit and assisted work

The September 20 artifact audit verifies 7/33 (21.2%) distinct original work orders with
retained source patches. For every counted item, stored patch bytes equal the Git
base-to-head diff and its registered SHA256. Retries do not add to the numerator;
the denominator remains 33. See the operator run report (not published).

This is not a 21.2% autonomous Hermes success rate. Five candidates are
agent-originated (15.2%, versus the initial 9.1%); one of these needed operator
recovery from a stopped diff loop. Two candidates were authored by the supervisor:
clock retry #10075, and a partial typed-UI change for #10133. The latter still needs
the optional-vector and teleport acceptance criteria. Both have explicit authorship
and needs-changes reviews in the live campaign. They are not completed work orders.

Further source-map/default-model trials failed after 21 and 31 calls. Giving Hermes
a concrete clock starter patch also failed after 45 calls of repeated reads. More
prompt detail and additional turns are therefore not demonstrated solutions. Keep
the narrower tools, verified filename guidance, repeated-cycle stops, and exact-head
compiler feedback; measure subsequent unseeded work separately. Preserve useful
failed-run drafts for review without converting a stopped agent into a successful
fix. Current recovery was operator-assisted, not a general automatic recovery feature.

The two supervisor candidates passed C#9 syntax parsing and diff checks, which do
not establish semantic compilation or behavior. Native verification remains blocked
by Rig's missing configured SSH identity. A running database job is not evidence
that a Unity compiler started. Restoring that authorized credential and executing
exact-head baseline/candidate checks is required before evaluating fix success or
publication. The normal campaign worker was restored after each controlled trial.


## Correction: autonomous success excludes operator intervention

The prior 20% goal-completion claim was incorrect. Supervisor-authored patches do
not measure Hermes performance, and manual recovery is not an autonomous completion.
The comparable autonomous authoring count is 4/33 (12.1%), excluding manually
recovered branch 8 and supervisor-authored branches 9 and 10. Even that is patch
production, not verified fixes. The 20% autonomous target remains unmet.

Future trials start without case-specific seed patches or hand-written repair hints.
Only reusable harness changes may vary. Automatic bounded recovery implemented in
the harness can be evaluated, but operator-written code or manual salvage cannot be
credited to it. Keep the original denominator and independently report compilation,
behavioral regression, review, and publication outcomes.

## Bounded automatic continuation (under evaluation)

A repeated-tool loop or allocated turn limit with an existing agent draft gets one fresh-context
continuation in the same worktree, under the same contract and isolation. Preparation
is not rerun, so existing edits and untracked tests survive. An unchanged worktree
still fails immediately. The default 180-turn cap is split into at most 150 authoring
turns and 30 continuation turns; the original wall-clock deadline is shared. A second
stall, timeout, or refusal mixed with edits remains a failure. No stopped run is
silently converted to a successful patch, and no supervisor supplies source changes.

The private transcript retains both attempts while the displayed stop summary uses
the latest attempt. Unit coverage verifies retained tracked/untracked edits, unchanged
scope and isolation, shared turn/time limits, a single preparation, second-stall and
timeout failures, and refusal integrity. Live results are recorded below; passing harness tests alone is not evidence of
a higher agent success rate.

Native infrastructure failures also remain terminal until an explicit retry. The
lane collector reads the latest exact-head, exact-environment jobs before invoking
the validator; a blocked transport result is reported with the retained branch,
rather than silently enqueueing it again and holding the campaign lock. Superseded
jobs and failures for other commits/environments do not block current evidence.


## Unseeded evaluation of the reusable harness

Executions 107 and 108 began at the original pinned base, without a seed patch,
previous candidate, investigation prose, or additional implementation hint. Only the
existing authorized write boundaries were reused. The original task/acceptance
criteria, human standings, model service, isolation, and validation gates remained.

Execution 107 made its own edit, stalled after 12 model calls, then finished in six
calls after the automatic fresh-context continuation. Branch 11's stored diff equals
its Git diff and SHA256. Execution 108 failed after 25 calls without edits and was
not retried as a draft. No operator copied or edited source in either run.

This changes comparable autonomous patch coverage from 4/33 to 5/33 (15.2%), excluding
manual recovery branch 8 and supervisor-authored branches 9/10. The 20% autonomous
target remains unmet. The recovered patch is not a verified fix: source review
found coordinate conversion before Unity world-ray calculation and absent regression
test changes. It is recorded as needs changes. Native checks remain unverified.

These two trials demonstrate that the automatic recovery path can finish an actual
agent draft; they do not establish a general success-rate or code-quality increase.
No case-specific repair was scheduled to inflate the result. See
the operator run report (not published) for exact identities and digests.


## Source-context experiment rejected for default rollout

A general pinned-source context bundle was tested on the same unseeded work order
as execution 108. It listed only scoped paths, preloaded only small explicitly
scoped source files, and kept source data untrusted. The helper passed focused
scope, symlink, dirty-worktree, size-limit and guest-delivery tests.

Execution 109 still made no patch and failed on repeated reads after 11 model calls,
versus 25 in execution 108. Failing sooner is not a success-rate improvement. The
experiment was reverted and was never promoted to the normal worker. This single
failure does not prove context bundles cannot help elsewhere; it provides no basis
to keep adding prompt material by default. Autonomous coverage remains 5/33, and
20% remains unmet. See the operator run report (not published).


## Scope feedback before finalization

The harness now checks tracked edits, deletions and new paths against the existing
write scope before accepting a normally completed agent conversation. A rejected
draft can receive one fresh-context correction using the same reserved turns and
original deadline as stall recovery. The agent must correct or undo its own changes;
the harness neither expands scope nor supplies a patch. A second scope failure or
an empty correction remains a failure. The parent authoring gate checks again.

This addresses a measured failure mode: execution 110 used the local Qwen profile
and finished 29 model calls, but its draft changed two unauthorized paths. It
produced no accepted changeset and was not manually salvaged. The normal worker
and relay were restored, and the temporary model service stopped. This trial does
not establish that switching models improves autonomous success.

Focused tests cover scope correction, rejection, empty drafts, unchanged index,
new files/deletions, bounded diagnostics and the existing shared recovery budget.
The scope-feedback change has not yet demonstrated a live success-rate increase.

Execution 111 tested this code with the same local Qwen profile and original
contract, from a clean pinned base. It stopped after 29 calls on an unchanged
terminal search, before producing a draft. The scope-correction path therefore
was not exercised live. No changeset was generated or recovered. All 157 focused
VM harness, loop-guard and branch-author tests passed, but those tests are not
agent efficacy evidence. The code is committed; this experimental runtime and
provider profile were not promoted to the normal worker. See
the operator run report (not published).


## Ranked read-loop cohort and bounded reorientation experiment

The next two already-scoped, unfinished implementation orders were frozen before
execution using existing human priority, not expected ease. Executions 112/113
used the normal model and unchanged contracts from clean pinned bases. They failed
after 45/16 calls on repeated reads of unchanged files, with no accepted patch.
Neither failure was manually recovered; the original denominator remains 33. See
the operator run report (not published) and its result report.

A follow-up harness experiment permits one fresh context after an observed tool
loop even without a draft. It supplies only a generic strategy reminder, no file
contents, proposed code, new scope or task-specific hints. The existing reserved
30 turns and original deadline still apply. An unchanged full turn-limit run,
interrupted refutation, second loop, investigation or timeout does not receive
another attempt. Focused VM, loop-guard and lane-execution tests pass. This is
not yet live efficacy evidence and is not promoted to the normal worker.

## Native verification transport repaired

The native worker services disabled SSH multiplexing and still referenced a
retired key. They now reuse existing authenticated Rig connections and select
the existing YubiKey identity for fresh login. No machine key was enrolled and
Hermes receives neither SSH credentials nor control sockets. Losing those
authenticated connections still requires YubiKey authentication.

A new unchanged baseline (branch 12, never counted as a changeset) passed real
Unity 6000.5.9f1 compilation on both the Windows worker and the macOS worker, leaving both checkouts clean.
The recorded exact-head jobs are 35/36 and validation 10. Existing autonomous
candidates 4/5/6 already had passing native jobs; candidate 7 had genuine compiler
failures, so those results were retained rather than reclassified as transport
failures. Candidate 11 still needs source changes. Compilation is not behavioral
verification. See the operator run report (not published).


## Read-range adapter regression

Live traces contain `read_file` requests using `start_line`/`end_line`. The
installed handler silently ignored those fields and repeatedly read offset 1
with the default 2000-line limit. A request for a different region could therefore
hit the unchanged-read cache and block without ever returning that region.

The campaign Hermes patch normalizes inclusive ranges to offset/limit, advertises
the aliases, and rejects invalid or conflicting ranges instead of silently
defaulting. All reads still use the original file tool and its path, secret,
device, output-size and dedup guards. No repository-specific paths or fixes are
provided. The regression fails against the actual old reader/cache and passes
against the rebuilt package; all eight range tests and eight existing report-tool
tests pass. This proves the adapter bug is fixed, not an agent success-rate gain.
See the operator run report (not published).

## Corrected-lane compiler feedback: database prerequisite

The corrected-lane path records native validation, but its failed candidates do
not enter the legacy dispatch repair loop. The original repair-source trigger
recognizes only `work_dispatch` bindings. Reusing the existing repair mechanism
therefore first requires an exact corrected-lane source binding.

Schema migration 8 allows that binding only for an authored lane's own candidate,
original source pin, selected origin, campaign trace, failed validation, tested
commit and log digest. It retains the legacy binding and the existing repair
attempt, lease, and result-integrity constraints. Regression tests reject
mismatched source hashes, log digests, validation IDs, traces, contracts and
excluded lanes; a valid source remains idempotent and claimable.

This migration is preparatory. It does not yet schedule lane repairs, and it has
not been applied to the live database. Remaining work is to bind the repair VM to
the immutable lane contract, exclude superseded/dropped lanes, resume queued
repairs from review-ready batches, and validate repaired heads through the native
pool with the existing bounded attempt ledger. Test that complete loop before
promoting it. Deploy all schema-consuming services together: version-7 workers
intentionally reject a version-8 database.

The ongoing read-range trial uses its frozen version-7 runtime and is unaffected.
No fixture-authored candidate from these tests contributes to campaign coverage.

The repair VM bridge now resolves corrected candidates through their immutable
lane/work-order IDs. It verifies the same source pin and original write scope,
rejects superseded or dropped contracts, and loads the candidate's exact failed
validation and CAS log. Ordinary authoring still requires an active authoring
state; the separate repair path does not relabel a finished lane as authoring.
Legacy dispatch repairs retain their existing identity checks. Tests exercise
both successful contract resolution and rejected cross-contract/scope requests.
Automatic lane scheduling, repair-attempt-scoped Rig capabilities, and native
revalidation remain to be connected before this path is enabled in production.
Rig currently accepts only authoring executions; merely allowing every authored
lane would revive expired authority and is not an acceptable shortcut. Bind a
repair capability to its live repair lease and revoke it when that lease ends.

Rig repair capabilities are now bound to the exact durable worker lease as well
as the lane, branch, validation and attempt. Each broker request rechecks that the
lease remains live and the lane remains current. Expired/replaced leases,
infrastructure backoff, cancelled runs, dropped work and superseded contracts
lose access. A replacement worker cannot revive an earlier token. Normal VM exit
also revokes its token through the resource cleanup stack. Existing authoring
tokens migrate without being reclassified as repair authority. These changes are
still local, pending completion and testing of automatic repair scheduling and
native revalidation; they have not altered the frozen live evaluation results.

## Corrected-lane repair scheduling connected

Corrected lanes now queue their exact failed native validation into the existing
bounded repair ledger. Review-ready batches resume that queue through ordinary
worker polling. Each repaired head is queued on both native platforms, then its
validation closes the current attempt or queues the next one up to the existing
three-attempt limit. A repaired branch is `stale`, not `registered`; the scheduler
recognizes only stale heads backed by an authored repair event. If the worker
stops after recording that event but before queueing checks, the next worker
queues checks without reauthoring or recovering source code manually.

Dropped, superseded and excluded lane candidates do not remain claimable. The
upstream issue is rechecked before a lane repair launches; a closed report is
excluded while retaining its history and original priority. Native infrastructure
failures remain separate from failed compiler validations.

Fixture integration tests exercise pass, bounded exhaustion, restart before
native enqueue, initial compiler-failure queueing, review-ready worker polling,
closed upstream reports and retired contracts. Existing campaign and capability
suites pass as well. These tests prove harness state transitions, not model
success or real Unity compilation. Production schema migration, service rollout,
and a live unseeded repair evaluation remain outstanding. No fixture patch is
included in autonomous coverage.

## Retire the no-draft restart experiment

The matched no-draft restart trials (114/115) and read-range comparison (116/117)
produced no accepted changesets. Remove automatic fresh-context restart when no
draft exists rather than keep another ineffective behavior enabled. Preserve the
reports, inclusive read-range fix, and bounded continuation of an agent's own
draft. VM and loop-guard tests pass after removing this experiment.

Rollout preflight found no active authors or queued/running native checks. The
only latest failed lane with an autonomous candidate is execution 97 / branch 7,
whose lane is already `failed` after an earlier repair failure and has no entries
in the bounded repair ledger. It is not eligible for the new authored-candidate
scheduler. Do not silently reset this particular lane to make an evaluation pass.
Keep prior failure history and use a general authorized retry path or a fresh
unseeded run when evaluating the deployed harness.

## Live rollout of lane repair runtime

Runtime `/nix/store/fdjn3gqw03asnidpqj84234ws1f611xa-data-tournaments` is deployed
with the patched Hermes reader. The database migrated from schema 7 to 8 after a
successful rehearsal on a local SQLite backup. All 33 selected origins, 117 lane
execution rows, 12 branches and 234,664 output entries survived unchanged. Eight
active services were restarted and their actual process environments verified;
all four campaign batches remain ready for approval. The public endpoint returns
its expected unauthenticated sign-in redirect. This is not a browser UX review.

Because NixOS manages `/etc/systemd/system` as a read-only link, the deployment
uses supported persistent drop-ins in `/etc/systemd/system.control/UNIT.d/` named
`zzzzzz-lane-repair-runtime.conf`. Systemd confirms these take precedence. Runtime
and Hermes package GC roots are retained. Retire these deployment overrides only
after a NixOS activation is verified to use schema-8-compatible source and the
patched Hermes package for every consumer. Do not simply restart old schema-7
workers against the migrated ledger. The pre-migration backup is retained locally;
restoring it after new work would discard history and is not an automatic rollback.

See the operator run report (not published) for services, paths,
backup location and verified counts. No lane was reset to obtain a successful
trial. Live repair efficacy and further unseeded authoring remain to be measured.

## Experimental balanced continuation budget

The fixed 150/30 split can strand much of the 180-turn allowance when an early
read loop interrupts an existing draft. Execution 118 stopped its first context
at 18 calls and exhausted the 30-call continuation; it produced no accepted
changeset. Prepare a matched 90/90 comparison on fresh worktrees rather than
recovering that draft. The aggregate configured limit remains 180, the shared
wall-clock deadline remains unchanged, and there are still at most two attempts.
No draft still means no continuation. Scope and validation requirements remain.

VM and loop-guard tests pass with balanced allocations, including odd and tiny
limits and deadline preservation. This is an experimental allocation, not a
proven efficacy improvement. The immutable deployed runtime and ongoing
execution 119 retain the original 150/30 split. Freeze and record the matched
trial only after the baseline cohort has terminated; do not change a running
agent's budget or interpret unit-test success as a new campaign changeset.

## Completed next-ranked evaluation: no gain

Executions 118 and 119 both terminated without a changeset. Both exhausted the
30-turn automatic continuation of their own drafts. The controller stopped and
the normal campaign worker resumed. No draft was manually recovered or supplied
to a later agent. The result is recorded in
the operator run report (not published).

Autonomous patch coverage remains 5/33 (15.2%), excluding manual recovery and
supervisor-authored branches. Three autonomous candidates passed both native
compiles; this is not a verified-fix rate. The experimental 90/90 allocation has
not been evaluated live and must not be presented as an improvement.

Evaluation policy: improve shared prompts, tools, scheduling and validation;
freeze scope and comparison conditions before runs. Do not provide ticket-specific
fixes, salvage failed drafts, reset selected lanes to manufacture success, or
count supervisor work as autonomous output. Preserve failed outcomes and all
original selected identities in the denominator.

## Balanced allocation result and retirement

The matched runs 120/121 produced one autonomous changeset and one failure.
Run 120 completed within 27 observed API calls without continuation; its patch
failed both native compilers with CS1061. Run 121 entered continuation but ended
after Hermes exhausted four response-continuation attempts. These observations
do not establish a benefit from the 90/90 allocation. Restore the default 150/30
split; retain the immutable experimental runtime and result report for audit.
The VM and loop-guard regression suites pass after restoration.

Run 121 also exposed an evidence-retention problem: its live log contains the
truncation diagnostic before a large partial response, while the final failure
summary says only `microVM exited 1`. The bounded head/tail capture can omit the
diagnostic. Fixing diagnostic retention should preserve the original failure,
not convert this run or its unfinished draft into a successful candidate.

Diagnostic retention now observes complete bounded lines during streaming, using
the existing exact diagnostic matcher, and preserves the latest recognized
failure if head/tail capture loses it. It neither interrupts a response nor
changes retry budgets. Quoted, embedded and oversized lines remain rejected.
Regression tests cover zero/nonzero exits, split UTF-8 input and capture overflow.
Replaying execution 121's final VM output reproduced the loss with head/tail
capture and recovered the actual four-continuation truncation diagnostic through
the stream observer. This is source-tested; production deployment is pending.

Repair execution failures now carry a typed `CommandExecutionError` when the
backend starts but exits nonzero. Their ledger classification is `command-error`,
separate from launch/transport exceptions. This does not infer a precise cause
from agent prose. Both classes share the same three-claim cap and backoff; older
infrastructure-error records still consume that allowance. Backoff is projected
as execution backoff, and Rig capabilities reject both failed lease classes.
Automation, authoring, retry-exhaustion and capability tests pass. Deploy the
worker and Rig capability consumers together; an older gateway does not recognize
the new classification. Do not interrupt or relabel the current live repair.

## Live automatic repair and diagnostics rollout

The shared repair worker advanced branch 13 from its failing candidate to
`b6c5527effd404f50c7178ce196e785257779881`. Native jobs 39/40 passed on Windows
and macOS for that exact head; repair events 24/25 record authored/passed.
Two earlier backend executions failed their read-loop guards before the third
completed. No supervisor patch or manual draft recovery was supplied. This is
evidence of the automatic compile-repair cycle, not behavioral verification.
Coverage remains 6/33 distinct autonomous changesets; four pass both compiles.

After confirming no active agents or native jobs, the diagnostic-retention and
failure-classification runtime was deployed to all eleven configured consumers.
The eight active services' process environments were verified. Runtime:
`/nix/store/l7kvdvkl3vwdgf1m442fsbckzbvv46x0-data-tournaments`.
Deployment uses persistent systemd overrides, with no schema migration or full
NixOS activation. See the operator run report (not published).

## Experimental evidence checklist prompt

Runs 122/123 failed after repeated reads despite existing warnings. Test a shared
prompt instruction to track acceptance criteria and established file/symbol evidence
with the already-enabled todo tool, and choose a new action after an unchanged-read
warning. No ticket-specific implementation advice, extra tool, recovered draft or
budget change is introduced. Compare the same two originals on fresh worktrees.
This is unproven and is not promoted to the normal worker.

The matched checklist trials 124/125 both failed, reproducing the baseline
stopping conditions: exhausted continuation and repeated identical failed reads.
No accepted changeset was generated. The first trial's observed calls did not
use todo_list despite the instruction. Retire the added prompt text, preserve
the immutable experiment and result report, and keep the normal worker on its
existing prompt. No draft was manually recovered; coverage remains 6/33.

## Assessment of Hermes `/goal`

Inspected the installed Hermes 0.21.3 `hermes_cli/goals.py` and `cli.py`,
alongside the campaign bridge's actual invocation. The bridge uses `chat
--query ... --oneshot`; it does not establish a persistent interactive goal.
The single-query CLI can run an outer goal loop for a Kanban worker, but that
path requires Kanban task state and is not a drop-in campaign flag.

The goal loop judges the latest response and requests another conversation
turn. Its turn count is an outer conversation count, not the campaign's
aggregate model-call allowance. Enabling it without shared budget accounting
would therefore change the experiment's resource limits. Its AI verdict also
does not replace checking the actual Git diff, native compilation, or defect
reproduction. Optional deterministic goal gates exist in the interactive goal
manager; their presence does not mean this campaign invocation runs them.

Do not enable goal mode merely to retry the same read loop more often. The
current failed cohorts show repeated reads and exhausted/truncated responses,
not evidence that an extra completion judge solves the failure. A future
integration must share the existing 180-call/7,200-second allowance, retain
independent artifact checks, and be evaluated on fresh original worktrees.
This is a source-level integration assessment, not a measured goal-mode trial
or evidence of improved changeset coverage.

## Terminal-only comparison and retained result

The isolated runtime offered `terminal,todo` instead of `terminal,file,todo`,
with only the source-edit instruction adjusted to match. The same two original
orders used in runs 122/123 and 124/125 started from fresh original worktrees,
without a supplied patch, recovered draft, scope expansion or extra budget.
The VM and loop-guard suites passed all 103 cases with the expected toolset
assertions adjusted. Live runs 128/129 nevertheless failed after 47/45 model
calls: each repeated an identical terminal command eight times with unchanged
results. Neither produced an accepted changeset. Do not promote this change;
the experiment patch remains solely as a reproducible record.

The final read-only audit for this experiment confirms six distinct original
orders with autonomous changesets out of the original 33 (18.2%), compared
with the initial three (9.1%). This is cumulative coverage across attempts,
not a per-attempt success rate or proof that a particular prompt caused the
increase. Branches 8/9/10 remain excluded as manual recovery or supervisor
authorship. Four autonomous candidates pass both native compile checks;
behavioral correctness is not established by that count, and branch 11 has a
source-review rejection. The 20% changeset threshold has not been reached.

Retain bounded continuation of an agent's own draft, exact-head automatic
compile repair, the read-range argument compatibility fix, diagnostic retention,
and failure classification with unchanged retry limits. Retire the unsuccessful
no-draft restart, 90/90 allocation, checklist prompt and terminal-only trials.
Both latest experiment controllers are inactive. All eight active production
consumers were verified on the retained `l7kvdvkl3vwdgf1m442fsbckzbvv46x0`
runtime, and its four changed Python files match the repository. Deployment
still uses persistent systemd overrides, not a full NixOS activation.

### Prepared runtime retention

A runtime copied into the Nix store for a staged rollout needs a registered GC
root immediately after creation. A store path in a report or a temporary JSON
manifest does not retain it. Before stopping services, verify that the runtime
exists and that the prepared GC root resolves to that exact path. Keep the active
runtime rooted through replacement and retain rollback configuration until the
new services pass health checks. For `python -m` services, both `PYTHONPATH` and
the working directory must point at the intended runtime.

An operator interruption of a live authoring attempt is a separate outcome from
an agent failure or completion. Preserve the transcript, record the intervention
and its reason, and retain the original selection and priority. Never count such
an interruption as an independently successful work order or a positive training
example.

### Repeatable Laya choice-order audit

Run `python3 -m bin.evaluate_local_decisions --client-source /path/to/reviewed/hermes-jev-skills --all-choice-orders --out /path/to/new-report.json` from this project. Add `--observations /path/to/provenanced.jsonl` for recorded work-order observations; otherwise the three built-in cases are synthetic fixtures. The evaluator sends each case with all six action orderings to the local endpoint, retaining provenance on every response. `choice_order_stability` is unknown if any ordering is missing or fails. Stability measures sensitivity to ordering, not correctness or work-order success, and grants no execution authority.

Use `--model english` or `--model multilingual` to compare another local Laya
checkpoint; the default remains `typed-decisions`. Keep the observation corpus
and all choice orderings identical. The recorded missing-result comparison in
the operator run report (not published) matched the supplied
label in 2 of 6 orderings, versus 3 of 6 for the typed checkpoint's earlier report.
Both changed their choice with ordering. These are six presentations of one
observation, not six independent outcomes or a calibrated accuracy estimate.
The comparison does not justify a checkpoint switch or execution authority.

### Interrupted repair drafts

Repair worktrees live under `DATA_TOURNAMENTS_HOME/repair-worktrees`, keyed by repository, starting head, repair contract and author context. The matching lock serializes access. A failed or interrupted backend preserves its tracked edits and untracked test files for an identical-contract retry; a different contract receives a separate checkout. A changed checkout HEAD is refused and retained for inspection. A refusal accompanied by draft changes is not accepted as a refutation. Successful backend completion still passes the existing scope, commit, validation and review gates; retained work is not evidence of success. Failed drafts remain on disk for inspection and require explicit cleanup when no longer needed.

### Laguna thinking trial

The pinned Laguna-XS-2.1-NVFP4 template at revision
`d32afde8b09af1539b49ff96ff5551c674485f8e` defaults `enable_thinking`
to false and does not reference `reasoning_effort`. The relay's existing
`reasoning_effort=low` therefore does not enable thinking for that template.

For a separate, recorded cohort, the relay service can set
`CAMPAIGN_ENABLE_THINKING=1`. This sets both the request field and the template
keyword to true; Hermes's explicit `reasoning_effort=none` recovery still sets
both to false. Output and turn budgets remain unchanged. The default remains
unchanged, and rollout must wait for current agents to finish so a single run
is not silently split across inference settings. Record the checkpoint,
setting, original work-order identity, tool-loop failures, and independently
verified outcome; enabling thinking alone is not evidence of improvement.

When a blocked campaign is retried with an unstarted repair already queued,
the worker preserves the previous execution-counter reset boundary. Fresh repair
work can proceed without renewing exhausted claims on other branches. If no
unstarted repair remains, an explicit retry retains its existing counter-reset
behavior. Neither path changes the bounded number of candidate repair attempts
or turns a failed validation into successful evidence.

### Reasoning experiments must configure the relay

Hermes `--reasoning` alone does not select the upstream effort. The trusted
campaign relay owns that setting and defaults to `low`. A host can set
`CAMPAIGN_LLM_REASONING_EFFORT` to `low`, `medium`, or `high` for a controlled
experiment. Invalid values fail closed. Output-token limits remain unchanged;
Hermes reasoning-off recovery still disables thinking and uses the compatible
`low` wire value. Keep experiments on an isolated relay and record both requested
and effective effort. An unmodified relay erases a CLI-only effort comparison.

Relay forwarding is necessary but insufficient for a reasoning trial. Check the
selected model's pinned chat template and backend before launching. Laguna's
pinned template consumes `enable_thinking`, not `reasoning_effort`: low/high
render the same prompt for either thinking state. Treat a low/high-only replay
as an invalid effort comparison, even when the relay forwards high correctly.
Changing thinking requires its own controlled experiment and must preserve the
reasoning-off recovery path. The audit report
the operator run report (not published) retains template identity and
rendered hashes; it does not claim live binary or generation equivalence.
