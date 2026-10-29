# Control pane HTML sketch

Open `index.html` directly in a browser, or serve this folder:

```sh
python3 -m http.server 4173 --bind 127.0.0.1 --directory projects/data-tournaments/prototypes/control-pane
```

Then visit http://localhost:4173/#workflow (or #runs with your own run-data.js).

A replacement-interface proposal for feedback before live integration; it does not replace the current Phoenix screens. No framework, install, model access, or backend is needed. Recorded runs shows a read-only snapshot from the deployed application's campaign ledgers and judgment export. The other three tabs are labeled synthetic, interactive sketches: edits and simulated decisions stay in the current tab, and reloading resets them. Export definition downloads a JSON sketch, not a backend configuration contract.

## Actual run evidence

`run-data.js` is a snapshot of a private deployment's records and is not part of the public copy; without it the Recorded runs tab says so and the three sketch tabs work unchanged. To use the tab, provide your own `run-data.js` that sets `window.RUN_EVIDENCE` (with `appBase` pointing at your deployment).

In the original snapshot, the default view includes three campaign ledgers: Unity Explorer's September 4 run, the August 27 signal-window campaign, and JS SDK Toolchain's September 5 campaign. Select a campaign and implementation lane to inspect its recorded status, exact validation summary, and review history. The audio restart lane demonstrates FAIL → PASS → PASS; the August campaign includes exhausted reviews and wrong-repository exclusions. Lane-level validation is kept separate from union checks and ship approval.

Saved priority judgments includes five selected comparisons from 50 exported judgments across three domains, with the original work-order text, verdict, rater, timestamp, confidence, and any saved rationale. Missing rationale is not invented. Saved candidate text is not independently verified code evidence, and no relationship between separate campaign and judgment records is assumed.

The snapshot captured read-only application records on 2026-09-07; its exact timestamp, source URLs, and SHA-256 source digests are in the file and exposed in the UI. All 38 lane summaries are retained, with full root-cause/review detail for the first two lanes of each campaign. The view does not auto-refresh, fetch remote data, change judgments, launch jobs, or publish PRs. Links open the original application. No raw session/CSRF attributes from source HTML are included. No recgo evidence was found in these selected records.

## Explore the interactive sketch

1. Open Workflow definition and select a domain. Its goal, seven stage prompts, sources, and decision owners have independent drafts.
2. In Select candidates, combine code exploration, Sentry issues, and recgo output. Expand Source locations to edit the sample references. The sources feed the same intake; the domain determines the evaluation goal.
3. Select each workflow stage to inspect its prompt, input/output, forward routes, and feedback routes. Priority and implementation quality default to human judgment and can be switched to LLM judgment.
4. In Priority review, prioritize two work orders, discard either or both, and record a reason. Lower priority alone leaves a work order eligible. Reset the sample pair to try another decision.
5. In Implementation review, inspect the example checks and diff. Give a judgment and request reimplementation; the pane returns to stage 4 with the same work-order ID and feedback. Try the failed-check scenario and the LLM autograder for the other return paths.
6. Accept an implementation and create its local pull-request preview. No external pull request is created.

## Workflow-improvement experiments

Open Workflow definition → Improve this workflow, or choose Use this failure in an experiment beneath a failed review in Recorded runs. This copies the observation and its provenance into a local draft; it does not change that work order or imply its failure was caused by the harness.

Define a hypothesis, allowed change surface, baseline harness revision, fixed model snapshot, separate search/held-out manifest references, and candidate-evaluation cap. Export experiment draft downloads a non-executable plan. Drafts are independent per example domain; reloading resets them. References are not verified, and different manifest names do not establish dataset disjointness. No experiment runs, scores, frontier, or promotion are simulated.

The paper-informed architecture and integration boundaries are in [Harness improvement](../../docs/design/harness-improvement.md). This outer loop improves how work orders are handled; the seven-stage loop still implements individual work orders. Evaluator isolation, protected held-out data, immutable attempt history, cost/quality comparisons, and human promotion approval are future runtime requirements, not capabilities this sketch enforces.

## Scope and open questions

The sketch demonstrates information architecture and decision controls. It does not simulate a full tournament or scheduler; the editable priority pair and implementation are independent fixtures, separate from the read-only records. Live history binding, source credentials/connectors, retry limits, concrete model selection, and real PR creation remain future integration work.

Feedback questions: are domain and source selection clear; do stage prompts and routing belong together; do the two human-review views expose enough evidence to decide?

## Verification

All checks ran in Chromium at 1440px and 390px; none produced document overflow, JavaScript errors, external requests, or (for recorded data) mutation requests.

- Harness planner: importing a real failed review, destination focus, original snapshot immutability, duplicate-attachment prevention, independent per-domain drafts, required fields, distinct manifest references, candidate-budget bounds, non-executable JSON export, reload reset; the recorded-data and review-loop checks were rerun; expanded evidence and planner fields fit.
- Recorded-data view: campaign/lane selectors, exact review ordering and validation notation, exhausted/wrong-repository states, pending SDK implementation evidence, all three judgment domains, navigation back to the sketch; both recorded-data sections and expanded source provenance fit.
- Review loop: source selection, independent domain drafts, definition export, required judgment reasons, ranking without discard, single/both discard, human and LLM rework, failed-check rework, accepted implementation to PR preview; navigation back to implementation focuses the stage heading and reveals its feedback on mobile. The static design detector ran in its reduced regex-only mode because its HTML parser dependencies were unavailable; it did not evaluate computed contrast.
