# Project-owned workflows and two operating loops

Status: proposal and source audit, 2026-09-16. No runtime migration or deployment.
Inspected repository revision: `1528599c0`.

The recommendation is to make Project → Workflow → Work order the product model.
A tournament orders eligible work; a separate execution loop implements and verifies
it. Prompt improvement runs offline against recorded outcomes. Start with the existing
`js-sdk-toolchain` project, interpreting the requested “JS SDK Toolkit” as that project.
Unity Explorer is the second, more demanding example. “Shandik” is interpreted as
“agentic”; this proposal does not depend on a new agent framework.

## What exists and why it feels too large

This is a source audit, not an inventory of live production rows. The main SQL file
declares 60 tables, and Python modules create additional tables. Sixty is therefore
not the total runtime table count. Table count alone is not the problem: overlapping
identities, configuration formats, and execution lifecycles are.

| Current implementation | Finding | Proposed destination |
|---|---|---|
| [`catalog.py`](../../bin/catalog.py), [`judgement_schema.sql`](../../bin/judgement_schema.sql) | Projects already own sources; goals are spread across campaign objectives, domain descriptions, and work-order text. | Explicit project goals and named source/prompt/goal sets. |
| `domain`, `campaign`, `campaign_domain_link` | Domain is a separate top-level configuration object; the link binds one campaign to one domain. | Workflow owns its selected sets and ranking rubric; campaign becomes a workflow run. |
| [`pipelines.py`](../../bin/pipelines.py), [`landscape/workflow_spec.py`](../../bin/landscape/workflow_spec.py), SweepSpec | Three overlapping descriptions of stages, review, and execution policy. | One versioned workflow definition; specialized runners implement its steps. |
| `finding`, `campaign_loop_lane`, `campaign_loop_work_order`, `fix_branch`, dispatch records | A piece of work acquires several identities and state histories as it moves. | One stable work-order ID, immutable revisions, and execution attempts. Findings become candidate work orders; branches are attempt outputs. |
| [`campaign_loop.py`](../../bin/campaign_loop.py), [`campaign_automation.py`](../../bin/campaign_automation.py), release workflows | Scheduler, automation coordinator, and release orchestration have different lifecycles. The first two are 1,568 and 4,761 lines at the audited revision. | One durable transition owner for the SDK loop; release orchestration remains an adapter until parity is demonstrated. |
| [`swiss.py`](../../bin/swiss.py), [`standings_view.py`](../../bin/standings_view.py) | There is already one Swiss scoring implementation and a derived standings view. | Retain the engine and projection, simplify their inputs. |
| [`prompts.py`](../../bin/prompts.py) | Prompt authority switches between local JSON and Langfuse based on configuration/credentials. | Local immutable prompt versions as authority; optional Langfuse export. |
| [`optimize.py`](../../bin/optimize.py) | Human labels, deduplication, and candidate promotion already exist; holdout and validation each stay at two examples for every dataset of seven or more. | Retain the evaluation approach, replace the split policy and promotion evidence. |
| [`deterministic_checks.py`](../../bin/deterministic_checks.py) | Checks already bind to head, commands, environment, and protected harness; each gate boots a fresh offline VM. | Preserve provenance and isolation; optimize inside equivalent trust boundaries. |

The Phoenix UI already reads SQLite and delegates mutations to Python. Keep that
ownership boundary during migration. Rewriting the UI in another language now would
add a second migration without fixing the domain model.

## Product model

Six things need names in the UI: **Projects, Sources, Prompts, Goals, Workflows, Work
orders**. Runs, comparisons, attempts, and evidence appear inside those objects.

```mermaid
flowchart TD
    P[Project] --> S[Named source sets]
    P --> M[Named prompt sets]
    P --> G[Named goal sets]
    P --> W[Versioned workflows]
    S --> W
    M --> W
    G --> W
    W --> R[Workflow run: frozen inputs]
    R --> O[Work orders]
    O --> T[Swiss comparisons]
    T --> Q[Derived priority queue]
    Q --> A[Execution attempts]
    A --> V[Tool verification]
    V --> J[AI review]
    J --> I[Integration verification]
    I --> H[Human acceptance / ship]
    V --> F[Recorded feedback]
    J --> F
    H --> F
    F --> E[Offline prompt evaluation]
    E --> M
```

Projects can define, for example, source sets `code`, `user-reports`, and
`release-evidence`; prompt sets `discover`, `prioritize`, `implement`, and `review`;
and goal sets `correctness`, `performance`, and `release-readiness`. A workflow selects
specific versions of these sets. Named sets are collections, not new orchestration
engines. Freeze membership and member versions when a run starts.

| Record | Minimum meaningful contents |
|---|---|
| Project | Stable ID, name, repository locations, active configuration revision. |
| Source | Project, kind, locator, extraction configuration; observations carry their own immutable source revision/digest. |
| Prompt version | Project, role, body, digest, parent version, evaluation evidence. Production is an explicit movable pointer with history. |
| Goal | Project, desired outcome, acceptance constraints, exclusions, tradeoffs. Version changes matter to ranking. |
| Project configuration | Versioned named set manifests referencing sources, prompt versions, and goal versions. |
| Workflow version | Project, selected sets, ordered steps, verifier profile, ranking policy, budgets, acceptance policy. |
| Workflow run | Workflow version, source snapshot, status, start/end; freezes the configuration actually used. |
| Work order | Project and owning workflow, stable ID, lifecycle, dependencies. |
| Work-order revision | Goal references, problem, evidence references, scope, acceptance criteria, revision digest; immutable. |
| Tournament and comparisons | Frozen eligible revisions, goal/rubric versions, seed, rounds; individual verdicts with judge identity and provenance. |
| Attempt | Work-order revision, initiating run, base/head, environment, author, lease, bounded retry state. |
| Evidence | Attempt/subject digest, kind, verifier identity/version, command or rubric, result, timing, log/artifact digest. |
| Event | Authenticated state transition, previous version, actor, reason, timestamp, idempotency key. |

This is a logical model, not a promise to fit production into a particular number of
tables. Use ordinary foreign keys for ownership and relationships; validate small
versioned manifests for set membership. Avoid replacing the existing schema with an
untyped universal JSON entity table or a full event-sourcing framework.

Derived views: standings, queue, current attempt status, and dashboard counts. Store
the ranking snapshot used at dispatch for audit, but do not maintain independently
editable copies of rank in a lane, branch, and work order. Enforce same-project
references and acyclic work dependencies. Workflow definitions and historical run
snapshots remain readable after a newer definition becomes active.

## Loop 1: choose what deserves work

1. Freeze sources and goals. Generate bounded candidate work orders with citations.
2. Check schema, source existence, project scope, duplicates, and prerequisites using
   code. A finding about another repository is routed explicitly, not implemented here.
3. Compare eligible work-order revisions under one shared goal/rubric. Keep independent
   goal queues where priorities are not comparable. To combine workflows, use an
   explicit project allocation policy or shared project rubric, not raw point totals
   from different tournaments.
4. Reuse the existing Swiss engine: 3/1/0 scoring, deterministic seed, no repeated pair
   under the same content/rubric, explicit ties/discards/skips. Preserve human-only
   queue ordering as the current default; AI ranking is a separately labeled proposal.
5. Dispatch from a standings snapshot only when dependencies and capacity allow it.
   Ranking must not preempt an attempt already executing. Urgent manual overrides
   carry an actor and reason.

Swiss is an economical ranking heuristic, not evidence of a statistically certain
total order. The current default `ceil(log2 N)` round limit does not prove confidence.
For illustration, 32 candidates take about 80 comparisons over five complete rounds,
versus 496 for all pairs. Near the dispatch cutoff, obtain additional comparisons or
human adjudication when the ordering is unstable. Track top-k stability and human
agreement; do not add a second rating algorithm before measuring a need.

One comparison must bind both work-order revision digests, goal/rubric version,
display order, and judge version. A changed work order or goal creates a new ranking
epoch. Equivalent text alone must not collapse distinct provenance-sensitive tasks.

Execution outcomes feed future evidence, but a compiler failure is not a pairwise
preference. Likewise, a tournament winner has not passed acceptance tests. Keep those
meanings distinct in both storage and UI.

## Loop 2: implement, verify, repair

Use a fixed, bounded state machine:

`ready → running → verifying → reviewing → accepted`

Verification or review failure creates a new attempt/revision through a bounded repair
edge. Infrastructure failure is recorded separately from product failure. Exhaustion
becomes `blocked` with an explicit reason. Shipping follows integration verification
and the existing human approval rule. Start with one author and one independent
reviewer; add specialist review for a concrete risk or unresolved disagreement.

The author receives a compact contract: pinned source, work-order scope, acceptance
criteria, commands, and resource budget. The reviewer receives the diff, source
context, acceptance criteria, and tool receipts. The author's explanation is context,
not proof. AI cannot overwrite a failed tool result or certify a command it did not run.

| Evidence class | What it establishes | What it does not establish |
|---|---|---|
| Lint/static rules | Specified syntactic and static constraints passed. | Correct behavior or complete security. |
| Compiler/type checker | Code meets that compiler's language/type constraints. | That a bug is fixed. |
| Regression/property/integration tests | Executed assertions held in the recorded environment. | Correctness outside those cases. |
| Performance measurement | Recorded workload met the specified measured budget. | General improvement across unrelated workloads. |
| AI review | A versioned judgment about requirements, design, edge cases, or test gaps. | Deterministic proof or execution evidence. |
| Human acceptance | Authorized acceptance of the exact reviewed revision and residual risks. | A substitute for missing required checks. |

Bug repairs should demonstrate an intended behavioral failure on the baseline and a
pass on the candidate. A missing dependency or a test that cannot compile is an
infrastructure/setup failure, not the intended RED. Feature work needs acceptance
tests; performance work needs reproducible measurements. Protect verifier inputs
from silent weakening, but allow intentional test changes through an explicit trusted
review path. Recheck the integrated revision because independently passing branches
can conflict.

Keep existing isolation and authenticated mutation boundaries. A simpler worker still
needs atomic claims, expiring leases with fencing against stale workers, idempotent
completion, and recovery after crashes. SQLite can own those on the pilot's single
coordinator host; workers on other hosts use its API, not a shared SQLite file over NFS.

## Fast verification and the SDK pilot

The SDK is simpler than Unity, but its current build is not small: the pinned offline
cache covers five package flows and eleven fixture flows. Start with one package and
one narrow work order, then validate its consumers before acceptance.

At the audited revision, the orchestrator host's canonical configuration (in the operator's private host repository)
sets these four gate commands/views:

| Gate | Command summary | View |
|---|---|---|
| 1 | `make build` | candidate-head |
| 2 | `syncpack list-mismatches` | candidate-head |
| 3 | `make build && jest ...` | candidate-head |
| 4 | `make build && jest ...` | trusted-base |

The two Jest commands exclude `test/sdk-commands/blackbox/`. Thus these gates do not
establish blackbox coverage. `trusted-base` is a distinct harness view, not a redundant
second spelling of the candidate gate. Each gate gets a fresh VM; builds in separate
gates cannot currently share their writable outputs.

Optimize in this order:

1. Cheap rejection first. Scope/manifest checks, syntax/lint where supported, and
   syncpack before the full build. Verify actual package scripts at the chosen source
   pin; do not invent a `lint` or `typecheck` target.
2. Prepare dependencies once per exact lock/toolchain contract. Reuse the checked
   offline cache and Nix toolchain. Preserve the distinction between installing
   dependencies successfully and passing SDK tests.
3. Build once within the candidate verification session. Investigate combining
   candidate build and candidate tests in one isolated session, with separate
   structured receipts and an audited intermediate artifact. Treat this as a change
   to the current isolation contract requiring equivalence/tampering tests, not merely
   deleting a shell command. Keep the trusted harness check independent.
4. Focused feedback during repairs. Run the changed package and targeted regression
   first. Use a verified dependency graph for affected consumers; unknown dependencies
   fall back to broader tests. Full required acceptance checks still run on the final
   revision.
5. Cache evidence only for identical inputs. Initially require exact head, verifier
   configuration, toolchain/lock, source view, environment, and protected harness.
   The existing validator already provides much of this; avoid another cache layer.
6. Review after useful tool evidence. A deterministic failure returns directly to
   repair with bounded diagnostics. AI reviews requirements and uncovered behavior
   after required tool gates pass.

Do not turn every edit into `nix build` of the platform. Nix supplies pinned tools,
dependencies, and final artifacts; the inner repair loop uses those tools in an
isolated writable checkout. Cache keys must distinguish candidate and trusted views.
Only move changed source/patches and required unavailable store paths between hosts;
keep scratch and measurements under `$REPO_ROOT`.

### Concrete first experiment

Use the existing SDK source pin `3a236ab909c08dc265a66125c7f118402ab3f3c9` as a replay
baseline, not an assertion that it is today's latest upstream. Select one independently
confirmed React ECS lifecycle regression from existing evidence, or a small confirmed
SDK bug if that case cannot be reproduced. The regression's precise behavior and
expected result must be confirmed before it becomes an evaluation label.

Define one project, source set `sdk-code-and-tests`, goal `preserve-lifecycle-behavior`,
four role prompts, and workflow `verified-repair`. Import a small bounded set of real
candidate work orders, preserve human ranking, dispatch one, record baseline/candidate
evidence, review, then integration-check. A successful replay is not deployment.

Measure baseline and proposed verifier on identical revisions, resource limits, and
cache conditions. Record preparation, VM startup, each build/test, time to first
actionable failure, total acceptance latency, CPU/RAM, reviewer tokens, and false
accepts/rejects on seeded known failures. Include clean and warm-cache cases separately.
Run paired AB/BA comparisons, predeclare a practical improvement threshold and sample
plan, and report paired confidence intervals. Extend sampling only under a declared
sequential rule. No speedup or significance is claimed in this design audit.

Mandatory failure cases: stale revision receipt; modified verifier; dependency or
harness change; missing fixture dependency; wrong project; changed rubric; crash after
claim; duplicate completion; exhausted repairs; and two individually green changes
that fail together. Cached artifacts must never let those cases pass.

Unity Explorer then uses the same records and transitions, with a different verifier
profile: fast C# checks where valid, targeted EditMode tests, PlayMode/player or device
checks when required, and an integrated build. A Unity-independent lint result cannot
stand in for Unity compilation or runtime behavior. Existing source adapters for
reports and telemetry feed source sets, not a second product model.

## Improving prompts without optimizing the wrong thing

Separate four objectives: discovery produces valid actionable work; ranking matches
explicit human priorities; authoring produces accepted changes; review catches real
defects with acceptable false positives. One judge-agreement score cannot represent
all four. Passing lint alone is not the optimization target either.

For each recurring failure, create a small behavioral evaluation: did the author run
the relevant test, did it stay in scope, did it cite actual evidence, did the reviewer
catch a seeded defect? Use tool events and artifacts as assertions where possible.
Use human labels for value judgments. Keep end-to-end held-out work orders to check
that better micro-evaluation scores translate into useful completed work.

The current optimizer's fixed two-example holdout is a priority fix. With two binary
accuracy labels, one answer changes accuracy by 50 percentage points. Exact-pair
deduplication also does not prevent related bugs/cards from appearing on both sides
of a split. Split by issue/campaign lineage (and time where practical), scale the
holdout with the independent dataset, and preserve disjoint groups. If groups are too
few, retain the incumbent and collect labels; do not manufacture confidence.

Use development data to propose one bounded prompt change, validation data to select
it, and a sealed test batch once to decide promotion. Repeated adaptive reuse of the
same holdout makes it development data; rotate future batches and log every decision.
Evaluate incumbent and candidate on paired tasks with repeated model runs where
needed. Require meaningful benefit with uncertainty reported, no protected-case
regression, and acceptable cost/latency. A token saving alone does not justify more
false accepts. Record immutable prompt versions and support rollback.

Start with short explicit instructions plus a few evidence-backed lessons. Keep
DSPy/GEPA as optional offline optimization tools once adequate data exists, rather
than importing their dependency closure into every validator runtime. An agent may
propose a reusable lesson; it must not silently promote its own production prompt.

## What to remove or defer

| Recommendation | Boundary |
|---|---|
| Remove Domains as a separate product root. | Preserve historical URLs through a read-only mapping to project/workflow/ranking context. |
| Consolidate campaign, lane, branch, and dispatch state around work orders and attempts. | Preserve old IDs and append-only evidence during migration. |
| Converge pipeline, SweepSpec, and WorkflowSpec into one format. | Start with the fixed SDK workflow; avoid a new general graph language. |
| Remove single-elimination synthesis from the default priority path. | Retire its runtime package only after checking standalone consumers; it serves a different use case. |
| Defer visual workflow designer and collaboration presence/notification machinery in the pilot. | Retain required identity, authorization, audit, and human decisions. |
| Use one local durable worker for SDK execution. | Do not require Temporal for this path; keep existing Unity release support until equivalent recovery and shipping behavior is proven. |
| Make Langfuse an optional observation sink. | Prompt versions and execution evidence remain available when the sink is unavailable. |
| Separate core Python, optimizer dependencies, and project verifier toolchains. | Keep Phoenix as the existing UI; measure closure/build effects before claiming savings. |
| Replace default large reviewer panels with one independent reviewer and risk-based escalation. | Evaluate defect recall on replay cases before reducing production review requirements. |

Do not delete audit/provenance tables merely to meet a table-count target. Remove
duplicated concepts and unused paths after the pilot demonstrates replacement behavior.

## Research checked for this proposal

Requested window: 2026-08-16 through 2026-09-16. Publication dates were checked
on the source pages, not inferred from search crawl dates or recent forum replies.
These posts inform the proposal; none establishes a universally best architecture.

| Primary source | Date and scope | Relevant conclusion / application |
|---|---|---|
| Google, [The Anatomy of Harness Engineering](https://developers.googleblog.com/the-anatomy-of-harness-engineering-how-to-evaluate-iterate-and-guard-ai-coding-agents/) | Sep 9, 2026; within window. | Fast behavioral assertions complement end-to-end evaluations. Apply to prompt changes and agent tool use. |
| Google, [4 engineering patterns behind the strongest AI Agents Challenge submissions](https://developers.googleblog.com/4-engineering-patterns-behind-the-strongest-ai-agents-challenge-submissions/) | Sep 2, 2026; within window. | Cheap checks before expensive inference; fallback models must pass the same validation. Adopt those principles without importing an event-bus framework. |
| DeepLearning.AI, [Building Adaptive AI Agents announcement](https://community.deeplearning.ai/t/new-course-enroll-in-building-adaptive-ai-agents/894827) | Aug 26, 2026; within window; official team announcement, not an Andrew Ng-authored essay. | Describes turning traces into reusable, human-approved skills. Supports a reviewed feedback loop; announcement alone does not validate an optimization algorithm. Full course page was unavailable to this audit. |
| Stanford HAI, [Your ‘For You’ Algorithm Disagrees With You](https://hai.stanford.edu/news/your-for-you-algorithm-disagrees-with-you) | Aug 18, 2026; within window; ranking research, not a coding-agent recipe. | Reports mismatch between engagement and stated values. Application here is an inference: optimize explicit project goals, not easy proxies such as number of green checks or generated patches. |
| Andrej Karpathy, [Verifiability](https://karpathy.bearblog.dev/verifiability/) | Nov 17, 2025; older background. | Resettable, efficient environments with automatic feedback favor optimization. Relevant to isolated reproducible verifier runs. No relevant past-month post was found in his blog index. |
| Stanford SAIL, [Fantastic Bugs and Where to Find Them in AI Benchmarks](https://ai.stanford.edu/blog/fantastic-bugs/) | Dec 13, 2025; older background. | Evaluation questions/labels can be defective; audit the benchmark rather than trusting a single score. |
| Google, [Measuring What Matters with Jules](https://developers.googleblog.com/measuring-what-matters-with-jules/) | Jun 22, 2026; older background. | Uses historical fixes and pre-fix states to evaluate proactive discovery against goals. Supports replaying known SDK work before adopting a new loop. |

DeepLearning.AI's AI Code Review announcement was published July 29, despite September
replies; it is not counted as past-month material. A relevant Andrew Ng-authored
past-month essay and a Stanford past-month coding-loop prescription were not verified.
The specific schema, migration, caching, and statistical recommendations above are
engineering conclusions from this repository audit, not claims endorsed by those authors.

## Migration and acceptance

1. Agree on this vocabulary and record mapping; inventory actual consumers and live
   data before deletion. Export a consistent backup and retain old IDs/provenance.
2. Build a read-only project/workflow/work-order projection of the existing SDK
   campaign. Compare work counts, ranking, current revisions, and required evidence.
   Do not invent source versions or reinterpret historical manual evidence as tool runs.
3. Implement the fixed workflow behind one transition owner. Route pilot writes to
   one authoritative path; avoid dual writers and a permanent parallel v2 framework.
4. Replay the SDK workflow and the mandatory failure cases above. Profile gates,
   evaluate candidate-session build reuse, and correct prompt evaluation splits.
5. Move the SDK UI path after parity; retire superseded paths for that project.
   Port Unity through its verifier adapter only after the SDK acceptance criteria pass.

Success means fewer concepts and required services, a queue whose priority can be
explained, resumable execution, faster actionable feedback, and unchanged or improved
defect detection. The deliverable of this audit is the proposal; no SDK run, migration,
new timing measurement, or production feature removal has been performed.
