# judgement-fabric

Design spec for a generic multi-rater judgment system on Langfuse's evaluator
pipeline. Replaces the "slopeorhot" proposal: one tool, many rubrics, many
rater types, one storage path. Status: draft; 5 design questions resolved (see
Decision log).

## Background

Langfuse's LLM-as-judge pipeline: `EvalTemplate` (versioned, Zod-validated
rubric prompt) → `JobConfiguration` (binds a template to traces matching a
filter, with sampling rate, delay, time-scope, per-config blocking) →
`JobExecution` (one run of one config against one trace) → `Score` (immutable
output, one row per scored field per execution).

Two reframings of the slopeorhot proposal (human raters as a parallel pipeline
with a wheel UI): "human-vs-LLM judge" is too narrow — agent-as-judge,
programmatic judge (CI rules) and rater-vs-rater are the same primitive; and
Langfuse's tool-style structured output for LLM judges is already the universal
interface — a human submitting via UI is a tool call.

## Core abstraction: one tool, many invokers

```
express_judgement(
  rationale: string,        // optional by default; reasoning before answer
  confidence: enum<L,M,H>,  // optional; defaults to "mid"; never AVG()'d
  verdict: enum<rubric>     // required; rubric-parameterized
)
```

Fixed signature; `verdict` enum bound late from the active `EvalTemplate`.
Every rater type produces an invocation of this shape; storage is identical.

Property order rationale → confidence → verdict is load-bearing: structured-
output backends (OpenAI strict mode, Anthropic tool use, outlines/guidance/
llama.cpp constrained decoding) generate properties in declared order, so the
LLM emits reasoning before committing to a verdict ("reason first, answer
second", ~5–15 points on judge-agreement benchmarks depending on rubric).
Relies on `additionalProperties: false`, `strict: true` (OpenAI) or equivalent,
grammar-constrained decoding for local models; plus post-validation that the
raw output emitted properties in declared order, so a provider regression is
caught rather than silently degrading.

A structurally-nested schema (`{rationale: ["text", {confidence: ["mid",
{verdict: "..."}]}]}`) would lock ordering more tightly but was rejected:
off-distribution shape hurts rationale quality on smaller models, parsers
become fragile, and it conflates generation order with data-model parent-child.
Re-evaluable per rubric.

## Rater types

`Score.metadata.rater = {type, ...}`:

| `rater.type` | Identifier fields | Authentication path |
|---|---|---|
| `llm` | `model`, `provider` | API key on the JobConfiguration |
| `human` | `userId` | Standard Langfuse user session |
| `agent` | `traceId` (the judging agent's own trace) | Same as parent agent's auth |
| `programmatic` | `source` (e.g. `"ci"`, `"webhook:foo"`) | Service token |

`rater.type` is the column the disagreement view groups on — any pair or
N-tuple of rater types, not just human vs LLM. Three LLM judges, one human and
a CI rule on one trace under one rubric → five Score rows on one ratingId
cluster; the view shows where they cluster and diverge.

## Rubrics

A rubric is an `EvalTemplate` row declaring:

- name — `code-style-tournament`, `chat-outcome`, `signal-classifier`,
  `customer-complaint-handling`, …; not code-specific.
- verdict enum — 2 (`a-wins`/`b-wins`), 4 (`good`/`bad`/`unclear`/`abstain`),
  8 (wheel slices) or N. Always reserves `skip` / `cant-judge`.
- confidence options — default `["low", "mid", "high"]`; overridable or
  disableable per rubric.
- rationale required? — per-rubric flag, default loose.
- prompt / instructions — drives both the LLM system prompt and the human UI
  instructions panel (single source of truth).

Langfuse-managed defaults live with `projectId: null`, `partner:
'judgement-fabric'`; projects clone and customize (same pattern as prompt
templates).

## Storage shape

Two `Score` rows per judgment, joined by a shared UUID:

| Score row name | dataType | value | notes |
|---|---|---|---|
| `judgement.verdict` | CATEGORICAL | one of the rubric's enum members | primary signal |
| `judgement.confidence` | CATEGORICAL | `low` / `mid` / `high` | charted as distribution, never AVG |

Verdict row `metadata`: `{"ratingId": "<uuid>", "rater": {"type": "human",
"userId": "..."}, "rubricVersion": 4, "rationale": "free-text, optional"}`.
Confidence row `metadata`: `{"ratingId": "<same uuid>", "rater": {...}}`.
`rater` is denormalized onto both rows so per-rater queries avoid the join.

Why two rows: one row buries `confidence` in JSON (uncharted by Langfuse's
distribution visualizations, JSON-extract in disagreement filters); four rows
(verdict, confidence, rationale, priority) is 4× rows for a free-text field
that cannot aggregate. The two charted fields are first-class; rationale is
read on drill-down. `priority` was dropped: it is a property of the trace
owner's queue, not of the rating.

## Submission semantics

Default loose: `verdict` required (submit enables on verdict-click);
`confidence` defaults to `mid` and is always stored (explicit-vs-default not
tracked in v1; `confidenceWasExplicit: true` is a trivial v1.1 add);
`rationale` optional, encouraged in UI copy.

Per-rubric override via the EvalTemplate `outputDefinition` Zod schema. Common
pattern: same rubric, two JobConfigurations — human raters loose, LLM raters
required rationale. Forced rationale on humans yields "ok"/"yes"/"sure" 500
times; LLMs always produce something, so requiring it is free.

## Auto-block

Per-rater-type-per-rubric, manual resume only. If a JobConfiguration's pending
queue exceeds threshold (raters out, bad LLM API key, failing CI webhook), that
rater type's path on that rubric blocks; other rater types continue. Resume is
a click in the admin UI — the existing LLM-judge-bad-API-key mechanism.
Auto-recovery on drain oscillates (grow → block → drain → unblock → grow);
manual forces acknowledgement.

## Versioning

Lock per `JobConfiguration`, not per `EvalTemplate`. Editing a template writes
a draft version; active JobConfigurations stay pinned until an admin bumps
them. New queue entries use the pinned version atomically at switch; in-flight
pending judgments stay on the pre-switch version. Old `Score` rows keep their
version tag; queries unify with `CASE WHEN` at read time. Same discipline as
Langfuse `Prompt` (`production` label moves; old traces keep their version).
No retroactive verdict migration in v1.

## Training pipeline

v1 is data-shape only: no training, serving or A/B. One export endpoint:

```
GET /api/public/v2/scores/export
    ?rubric=<name>
    &rater_type=<llm|human|agent|programmatic>
    &since=<timestamp>
    &dataset_run_id=<optional>
```

One JSON object per line, joining Score + Trace + EvalTemplate:

```json
{
  "ratingId": "<uuid>",
  "rubric": "code-style-tournament",
  "rubricVersion": 4,
  "instructions": "<the rubric's prompt blurb>",
  "trace": {"input": "...", "output": "..."},
  "judgement": {"verdict": "a-wins", "confidence": "high", "rationale": "..."},
  "rater": {"type": "human", "userId": "..."},
  "createdAt": "..."
}
```

Nullable fields reserved for future training metadata (`trainedFrom`,
`trainingRunId`, `validationSetHash`, …) so v1.1 adds training without
migration. Why not the full pipeline: the distribution is unknown until a few
thousand judgments exist, and the rater app + comparison view justify the
project alone. No stub "Export Training Data" button — a button that goes
nowhere is worse than none; the endpoint is documented.

## Eval-of-eval loop guard

Inherited from the `langfuse-*` environment exclusion in `createEvalJobs`.
Internal LLM calls from the rating UI (e.g. auto-classifying rationales) are
tagged `langfuse-judgement` environment and never become things to rate.

## Comparison view (the load-bearing feature)

Given multiple rater types on the same trace under the same rubric, surface
agreement and divergence. Queries:

1. Agreement matrix per rubric — "on `code-style-tournament`, humans and
   gpt-4o agree 73%; mostly diverge on Slope-and vs Hot-but; confidence-
   weighted agreement 81%."
2. Divergent traces ranked by confidence-product (both highly confident →
   most interesting).
3. Per-prompt-version effect — did `production-system-prompt` v12 produce more
   disagreement than v11? (joins Langfuse prompt versioning).
4. Per-rater calibration — Alice scores `low` confidence 78% of cases, Bob
   12%.

All reduce to SQL on Score + Trace + a ratingId join for confidence pairing.

Also unlocked: cross-rubric judge calibration (which rubrics have the lowest
LLM-vs-human agreement), prompt-eval feedback ("v12 produced 40% more `bad`
verdicts than v11" → pin v11), rubric A/B (two JobConfigurations on the same
pool with different rubric versions).

## Deferred to post-v1

- Retroactive verdict migration (project old Score rows onto renamed slices). v1.1+.
- `confidenceWasExplicit` metadata bit. v1.1+ if data justifies.
- Per-rater calibration reweighting — a statistical problem, not storage.
- Training pipeline (harness, serving, A/B, validation). v1.1+.
- Nested-ordered schema as a per-rubric `outputShape: "flat" | "nested-ordered"` flag.

## Implementation surface in Langfuse (reference, not v1 commitments)

| Area | What changes |
|---|---|
| `prisma/schema.prisma` | Add `JobConfiguration.evaluatorType: enum {LLM, HUMAN, AGENT, PROGRAMMATIC}` and `JobConfiguration.templateVersion: int` (replaces "track latest"). |
| `packages/shared/types` | Zod schema for the `express_judgement` tool signature, parameterized by EvalTemplate. |
| `worker/src/features/evaluation/evalService.ts` | `createEvalJobs` routes to LLMJudgeQueue / HumanPendingQueue / AgentJudgeQueue / ProgrammaticQueue by `evaluatorType`. Loop guard already free. |
| `worker/src/queues/` | New `HumanPendingQueue`, `AgentJudgeQueue`, `ProgrammaticQueue`; all write Score rows via `buildEvalScoreWritePayloads`. |
| `web/src/features/evals/server/router.ts` | tRPC: list pending, submit judgment, get past judgments. |
| `web/src/features/evals/components/` | Wheel UI component, comparison view component. |
| `web/src/features/prompts/server/handlers/` | JSONL export endpoint. |

Not in v1: training pipeline; rubric editor UI (admins edit EvalTemplate JSON
via existing template admin); real-time double-blind pair-rater workflow (data
shape supports it); auto-classification of free-text rationales; rater
fairness / calibration adjustments.

## Decision log

1. Score grouping → 2 rows (verdict + confidence) joined by
   `metadata.ratingId`; originally 4, cut after dropping `priority` and
   re-conceiving `intensity` as `confidence`.
2. Auto-block resume → manual, per-rater-type-per-rubric.
3. Training pipeline scope → data-shape only; documented JSONL export.
4. Rubric versioning → lock per JobConfiguration; template edits are drafts;
   admins pin explicitly; no retroactive migration.
5. Submission semantics → loose by default; per-rubric override.

Reframings: wheel-UI-first proposal generalized to one tool / many rater types
/ many rubrics; `intensity: 0..1` (drag distance from wheel center) rejected as
semantically muddy in favour of `confidence: low|mid|high`; `priority` dropped.
