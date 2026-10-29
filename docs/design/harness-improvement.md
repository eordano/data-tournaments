# Improve implementations; separately improve the harness

Status: design incorporated into the standalone control-pane prototype. This does not add a production optimizer or change scheduler behavior.

## Research basis and limits

Lee et al., [Meta-Harness: End-to-End Optimization of Model Harnesses, arXiv:2603.28052v1](https://arxiv.org/html/2603.28052v1), searches executable harnesses using selectively retrieved prior source, scores, and execution traces (§3). Appendix D recommends navigable artifacts, cheap interface checks, and evaluation outside the proposing agent. Multi-objective comparisons retain quality/cost trade-offs rather than forcing one score. The TerminalBench-2 experiment searches and evaluates on the same benchmark (§4.3); it is not a held-out generalization result. These are design inputs, not evidence that our workflow will improve.

The architecture below is our application of those ideas. Human approval, credential boundaries, and deployment restrictions are project policy.

## Two loops, different objects

The existing seven-stage loop still selects and filters candidates, ranks work orders, implements, validates, grades quality, and prepares a PR. Failed checks or quality feedback return the same work order to implementation with a new attempt ID.

The outer loop instead proposes a new harness version: prompt construction, retrieval/context selection, environment discovery, or orchestration code used across work orders. A repository issue, Sentry trace, or recgo observation can motivate a hypothesis, but none automatically authorizes a workflow change. The original domain goal and work-order priority tournament stay separate from empirical harness comparisons.

Proposed lifecycle:

1. Inspect any relevant prior attempts and establish a baseline. Record the exact failure evidence and a falsifiable hypothesis; permit retrieval across earlier versions, not just the last winner.
2. Author an immutable candidate version. Record every inspected evidence reference and any parent versions. Test one suspected cause at a time when possible; distinguish a prompt change from a control-flow change.
3. Run cheap interface and permission checks before expensive tasks. An independent evaluator runs baseline and candidate on the same pinned search tasks, environment, model configuration, tools, grader, and budgets.
4. Compare per-task outcomes, regressions, accepted-task rate, tokens, and elapsed time. Retain non-dominated candidates only among comparable completed evaluations. Missing results remain unknown; failed authoring, human routing, validation, and acceptance are distinct outcomes.
5. Evaluate a frozen candidate on separately held-out tasks. Keep their contents and results out of proposer feedback. Human review can then approve the exact revision for a future campaign; deployment remains a separate explicit action.

## Experience archive, not a rolling summary

Keep immutable version and attempt records even after a retry succeeds. Counts may project each work order's latest state; the audit path must retain earlier failures. A summary is an index into evidence, never its replacement. Example future layout, not directories created by this prototype:

```text
experiments/<experiment-id>/
  manifest.json                 # domain, baseline, model, task and evaluator pins
  versions/<content-digest>/
    harness/                    # exact source and prompt/configuration snapshot
    hypothesis.json             # proposed cause, expected effect, inspected references
    attempts/<attempt-id>/
      environment.json          # capabilities actually observed; unknowns explicit
      events.jsonl              # prompts, tool calls/results, public outputs, transitions
      checks.json               # commands, exit codes, revision, skipped/missing states
      metrics.json              # per-task outcomes, units, cost/time observations
      artifacts.json            # typed references, checksums, availability
```

Store evaluator-only held-out artifacts in a separate access-controlled location, not beneath the proposer-readable archive. Do not log credentials or hidden model reasoning. Redact sensitive source data under an explicit policy and record redactions; restrict each domain's access. Logs are untrusted evidence, never instructions granting new permissions. The proposer cannot modify the evaluator, protected datasets, budgets, credentials, or approval policy.

Capture availability separately from activity: a durable claim is not a heartbeat. Count selected-but-unclaimed work as queued; carry reused outcomes by work-order identity across run boundaries. Keep requested/running release revisions and deployment health separate from campaign progress. These remain integration requirements; the prototype does not fix production projections.

## First experiment to evaluate

The September 4 audio restart lane's first review identifies discrepancies between claimed and executed test evidence, including a headless-audio limitation. It is a useful search example, not proof that context injection fixes the problem. Compare the unchanged harness with one that supplies a bounded environment-capability snapshot and retrieves prior relevant check failures before implementation. Preserve the original checks, grading rules, and completion logic; test whether fewer outputs claim checks that were not meaningfully run, without increasing regressions or excess retries.

Pin a small, diverse set of historical failures and separate holdout cases. A five-candidate pilot is a proposed starting cap, not an observed optimum. Add evaluator-enforced time/token limits before launching anything. Report regressions and uncertainty alongside any gains; do not promote from pairwise popularity or a single successful run.

## Prototype contract

In Recorded runs, a failed review can be copied into a local experiment draft. Workflow definition contains the planner: hypothesis, allowed change surface, baseline/model references, search and held-out manifest references, and candidate budget. Its export is explicitly non-executable and not evaluated. It retains the selected original review and source provenance without mutating the captured run.

References are unverified strings at this stage. The sketch only rejects blank fields and identical manifest references; dataset disjointness and isolation require evaluator enforcement. Raw code/tool logs absent from the compact snapshot remain missing. No scores, Pareto frontier, automated optimization, model calls, or live promotion are fabricated.
