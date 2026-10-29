/* Experiment-planning sketch only. No evaluator, model, scheduler, or promotion is invoked. $, esc, focusHeading, downloadJSON, options, and link come from control-pane.js. */
(() => {
  "use strict";
  const plans = new Map();
  const domain = () => $("#domain").value;
  const plan = () => {
    if (!plans.has(domain())) plans.set(domain(), { open: false, hypothesis: "", baseline: "", model: "", search: "", heldout: "", candidates: "5", scope: "context", evidence: [] });
    return plans.get(domain());
  };
  let focusOnOpen = false;
  const field = (key, label, placeholder) => `<div><label for="experiment-${key}">${label}</label><input id="experiment-${key}" data-experiment-field="${key}" value="${esc(plan()[key])}" placeholder="${esc(placeholder)}" required></div>`;

  window.renderHarnessPlan = () => {
    const p = plan();
    $("#harness-plan").innerHTML = `<details class="harness-plan card" ${p.open ? "open" : ""}>
      <summary>Improve this workflow</summary>
      <div class="harness-content"><h2 tabindex="-1" id="harness-heading">Test a better way to do the work</h2>
        <p class="harness-intro soft">Rework changes one implementation. This outer loop proposes a new version of the prompts, context retrieval, or orchestration used across work orders. It does not change the active workflow.</p>
        <ol class="harness-route" aria-label="Proposed experiment sequence"><li>Inspect prior evidence</li><li>Propose a version</li><li>Smoke-test, then evaluate</li><li>Human promotion review</li></ol>
        <form id="harness-form">
          <div class="harness-grid"><div>
            <h3>Hypothesis and evidence</h3>
            <label for="experiment-hypothesis">What would change, and why should it help?</label>
            <textarea id="experiment-hypothesis" data-experiment-field="hypothesis" required rows="4" placeholder="Name a failure, the proposed change, and what would disprove your hypothesis.">${esc(p.hypothesis)}</textarea>
            <label for="experiment-scope">Change surface</label>
            <select id="experiment-scope" data-experiment-field="scope">${options([["context", "Context retrieval / environment discovery"], ["prompts", "Prompt construction"], ["orchestration", "Orchestration / recovery code"]], p.scope)}</select>
            <p class="hint">The proposer cannot edit the evaluator, held-out data, permissions, or approval gates.</p>
            <div class="harness-evidence"><h3>Attached observations · ${p.evidence.length}</h3>
              ${p.evidence.length ? p.evidence.map(e => `<details><summary>${esc(e.laneTitle)} · ${esc(e.review.cohort)}</summary><p class="hint">${esc(e.campaign)} · captured ${esc(e.capturedAt)}</p><p class="prose">${esc(e.review.text)}</p>${link(e.url, "Original review record")}</details>`).join("") : '<p class="hint">No evidence attached. Open Recorded runs and choose “Use this failure in an experiment.” You can also draft a hypothesis without attaching a snapshot.</p>'}
              <p class="hint">Attachments are observations, not proof of a harness defect. Full code and raw tool traces still need to be retrieved from the source archive. Draft domain selection does not bind or modify the source campaign.</p>
              <a href="#runs">Inspect recorded runs</a>
            </div>
          </div><div>
            <h3>Comparison contract</h3><p class="hint">Required references are planning inputs, not verified artifacts. Five candidates is an editable starting budget, not an active run.</p>
            <div class="harness-fields">
              ${field("baseline", "Baseline harness revision", "Commit or content-addressed revision")}
              ${field("model", "Fixed model snapshot", "Exact model/configuration identifier")}
              ${field("search", "Search-set manifest", "Visible to the proposer")}
              ${field("heldout", "Held-out manifest reference", "Evaluator-only data; never proposer feedback")}
              <div><label for="experiment-candidates">Maximum candidate evaluations</label><input id="experiment-candidates" data-experiment-field="candidates" type="number" min="1" max="50" step="1" value="${esc(p.candidates)}" required></div>
            </div>
            <p class="hint">The evaluator must check dataset disjointness, pin the environment, and enforce runtime/token limits before launch. Different manifest names alone do not prove separation.</p>
          </div></div>
          <div class="harness-policy"><h3>Evidence required before promotion</h3><p>Keep every attempted version, including failures. Compare accepted-task rate and regressions alongside measured input/output tokens and elapsed time. No weighted winner is assumed. Run the same fixed checks outside the proposer, then review held-out results and the exact candidate revision.</p><p><strong>Not evaluated.</strong> No performance scores, frontier, or promotion decision exist in this sketch.</p></div>
          <p id="experiment-error" class="field-error" role="alert" hidden></p>
          <div class="editor-actions row"><p class="hint">Local draft only · exporting starts nothing</p><button class="button secondary" type="submit">Export experiment draft</button></div>
          <p id="experiment-status" class="hint" role="status"></p>
        </form>
        <p class="harness-reference small">Adapted from ${link("https://arxiv.org/html/2603.28052v1", "Meta-Harness, §3 and Appendix D")}. Our human promotion gate and deployment boundaries are project policy, not experimental results from the paper.</p>
      </div></details>`;
    $(".harness-plan").addEventListener("toggle", event => { p.open = event.target.open; });
    if (focusOnOpen) {
      focusOnOpen = false;
      requestAnimationFrame(() => focusHeading($("#harness-heading")));
    }
  };

  window.seedHarnessExperiment = evidence => {
    const p = plan();
    if (!p.evidence.some(e => e.url === evidence.url)) p.evidence.push(structuredClone(evidence));
    p.open = true;
    focusOnOpen = true;
    if (location.hash === "#workflow") window.renderHarnessPlan();
    else location.hash = "#workflow";
  };

  document.addEventListener("input", event => {
    const key = event.target.dataset.experimentField;
    if (key) {
      plan()[key] = event.target.value;
      $("#experiment-status").textContent = "";
      $("#experiment-error").hidden = true;
    }
  });
  document.addEventListener("submit", event => {
    if (event.target.id !== "harness-form") return;
    event.preventDefault();
    const p = plan();
    const empty = ["hypothesis", "baseline", "model", "search", "heldout"].find(key => !p[key].trim());
    if (empty || p.search.trim() === p.heldout.trim()) {
      const error = $("#experiment-error");
      error.textContent = empty ? "Fill in every required reference and the hypothesis before exporting." : "Use distinct search and held-out manifest references. The evaluator must also verify their contents do not overlap.";
      error.hidden = false;
      $(`#experiment-${empty || "heldout"}`).focus();
      return;
    }
    downloadJSON(`${domain()}-harness-experiment-draft.json`, {
      schema: "data-tournaments/harness-experiment-draft/v1", sketch: true, executable: false,
      domain: domain(), hypothesis: p.hypothesis.trim(), changeSurface: p.scope,
      baselineRevision: p.baseline.trim(), fixedModelSnapshot: p.model.trim(),
      searchManifest: p.search.trim(), heldoutManifest: p.heldout.trim(),
      budget: { maxCandidateEvaluations: Number(p.candidates), runtimeLimit: null, tokenLimit: null },
      observations: structuredClone(p.evidence),
      evaluation: { status: "not-run", owner: "independent-evaluator", requireSmokeTest: true, requireDisjointSets: true, heldoutVisibleToProposer: false, metrics: ["accepted-task-rate", "regressions", "input-tokens", "output-tokens", "elapsed-seconds"] },
      retention: { allAttempts: true, rawArtifactsRequired: true, summariesReplaceArtifacts: false },
      promotion: { status: "not-eligible", requiresHumanApproval: true, changesActiveWorkflow: false },
      unresolved: ["Verify artifact references and dataset disjointness", "Pin environment and evaluator revisions", "Set and enforce runtime/token limits", "Run paired baseline/candidate evaluation and held-out assessment"],
      reference: "https://arxiv.org/html/2603.28052v1"
    });
    $("#experiment-error").hidden = true;
    $("#experiment-status").textContent = "Experiment draft exported. No evaluation, workflow change, or deployment was started.";
  });
})();
