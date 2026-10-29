# Control pane prototype

<!-- impeccable:product-schema 1 -->

## Platform
web

## Users
The human in charge of a domain's repository improvement workflow.

## Product Purpose
Define the steps from candidates across several sources to reviewed implementations and pull requests. This standalone HTML sketch is for user feedback before connecting the replacement interface to live data.

## Capabilities and Constraints
The user's requested sequence is candidate selection, candidate filtering, pairwise work-order prioritization, implementation, check evaluation, implementation quality grading, and pull request creation. Candidate sources are independent of the domain: code exploration, Sentry issues, and output from projects/recgo can feed the same pipeline. Both check evaluation and quality grading can return work to implementation. The current human gates are pairwise priority with optional discard, and final implementation quality. The operator can choose human or LLM quality judgment.

The workflow and review prototypes use synthetic examples, tab-local edits, and simulated decisions. A separate, default Recorded runs view shows a static read-only snapshot of actual campaign evidence and saved judgments. It must not execute code, call models, publish pull requests, or mutate the existing application's data. The user requested real run data after the initial HTML sketch; inspecting recorded evidence precedes live integration.

Workflow definition also contains a local harness-experiment planner, informed by Meta-Harness (arXiv:2603.28052v1). Failed review evidence can seed a hypothesis about prompt construction, context retrieval, or orchestration. This is a separate outer loop, not work-order reimplementation. Exports describe a fixed baseline/model, search and protected held-out evaluation, retained attempt history, independent evaluation, and human promotion review. References and budgets remain unverified planning inputs; there is no live optimizer or promotion.

## Evidence on Hand
The user brief; ../../ui/lib/tournament_ui_web/live/start_live.ex; ../../ui/lib/tournament_ui_web/components/judge_verdict_components.ex; ../../ui/assets/css/app.css; run-data.js (three deployed campaign ledgers and five selected comparisons from 50 exported judgments, with capture timestamp and source provenance).

## Open Decisions
Exact domain prompts, model choices, retry budgets, and backend bindings await feedback. This sketch does not establish new backend contracts.
