---
version: 1
slug: "index-html"
primary_target: "index.html"
related_targets: ["control-pane.css","control-pane.js","run-evidence.js","run-data.js","harness-plan.js"]
---

# Control pane

Mode: Operate. Scope: standalone HTML feedback prototype, including the read-only Recorded runs view and the workflow, priority-review, and implementation-review sketches.

The operator selects a domain, configures code/Sentry/recgo candidate sources, and edits seven stage prompts and routing rules. Domain goal and input source remain separate concepts. Human priority/discard and implementation-quality review are the default gates.

Use the domain bar above a stage rail, prompt editor, and routing context. Review views foreground the original source evidence and the operator's decision. The signature interaction returns the same work order with actionable feedback to implementation, with destination focus and feedback visible.

Recorded runs is the default view: campaign/lane selectors expose actual status, check summaries, and chronological review output; saved comparisons show the recorded human verdict and original candidate text. Missing evidence is named, not inferred. Exact source links and capture provenance remain available. This read-only snapshot is separate from the synthetic, editable examples on the other tabs.

This is an HTML-first sketch under the existing neutral/system-font/orange visual vocabulary. Live integration, model choices, retry limits, and precise source configuration await feedback.

An inherited, collapsible planner above the seven stages distinguishes improving a harness from reworking an implementation. A failed recorded review can seed a local experiment while retaining source provenance; the planner opens and receives focus. Hypothesis, version/model pins, evaluation splits, and candidate budget export as a non-executable draft. No evaluation, live binding, or promotion is implied. Original run records remain untouched and missing raw traces stay explicitly unavailable.
