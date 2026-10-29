/* Standalone interaction sketch. All data and decisions live in this browser tab. The helpers before `sources` are also used by harness-plan.js and run-evidence.js. */
"use strict";

const $ = selector => document.querySelector(selector);
const esc = value => String(value ?? "").replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const focusHeading = heading => { heading.focus({ preventScroll: true }); heading.scrollIntoView({ block: "start", behavior: "instant" }); };
function downloadJSON(name, value) {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}
const tag = (text, kind) => `<span class="status-tag${kind ? ` ${kind}` : ""}">${text}</span>`;
const note = (title, body, extra = "") => `<div class="feedback-note callout"><strong>${title}</strong><p class="wrap">${body}</p>${extra}</div>`;
const options = (list, current) => list.map(([value, label]) => `<option value="${esc(value)}"${value === current ? " selected" : ""}>${esc(label)}</option>`).join("");
const link = (url, label) => `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
const pageHeading = (title, lede, action) => `<div class="page-heading row"><div><h1>${title}</h1><p class="soft">${lede}</p></div>${action}</div>`;
const arrow = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 10h13m-5-5 5 5-5 5"/></svg>';
const sources = {
  code: { name: "Code exploration", description: "Find issues by exploring a repository.", label: "Repository path", location: "projects/data-tournaments" },
  sentry: { name: "Sentry", description: "Bring in errors, traces, and affected-user evidence.", label: "Sentry project / issue filter", location: "example-project · is:unresolved" },
  recgo: { name: "recgo output", description: "Extract candidates from recordings and transcripts.", label: "Output path or reference", location: "projects/recgo · example transcript" }
};
const domains = {
  correctness: { name: "Correctness & reliability", goal: "Find and fix reproducible failures without introducing regressions.", criterion: "reproducibility, user impact, and strength of evidence" },
  security: { name: "Security & privacy", goal: "Identify and fix exploitable trust-boundary and data-handling failures.", criterion: "exploitability, exposure, and confidence in the evidence" },
  maintainability: { name: "Architecture & maintainability", goal: "Reduce coupling and duplication that make changes risky or slow.", criterion: "change friction, blast radius, and actionability" }
};
const stages = [
  { id: 1, name: "Select candidates", owner: "LLM · source intake", description: "Turn evidence from your selected sources into candidates for this domain.", input: "Code, Sentry issues, recgo output", output: "Candidates with source evidence", variables: ["goal", "sources", "repository"],
    prompt: "Find actionable candidates that serve this domain's goal:\n{{goal}}\n\nExplore the selected sources in {{sources}}. For code, inspect {{repository}}. For Sentry, retain issue and trace references. For recgo output, retain recording or transcript references and timestamps.\n\nFor each candidate, explain the problem, evidence, affected behavior, and a possible acceptance check. Keep its origin attached. Do not invent evidence or begin implementation.",
    routes: [{ name: "Candidate found", detail: "Keep its source and evidence attached.", next: 2 }, { name: "No actionable evidence", detail: "Record an empty intake and wait for more source material." }],
    sample: "candidate: C-014\nsource: Sentry\nevidence: example trace\nproblem: retry loses work\nnext: filter candidates" },
  { id: 2, name: "Filter candidates", owner: "LLM · eligibility", description: "Decide which candidates are useful enough to become work orders.", input: "Candidates + original evidence", output: "Work orders or discard reasons", variables: ["goal", "candidates"],
    prompt: "Review {{candidates}} against {{goal}}.\n\nDiscard duplicates, unsupported claims, out-of-scope issues, and candidates with no actionable change. Record a specific reason for every discard.\n\nPromote each remaining candidate to a work order with the problem, source evidence, scope, and acceptance criteria. Preserve links to every contributing source. Do not rank or implement the work orders yet.",
    routes: [{ name: "Proceed", detail: "The candidate becomes a work order.", next: 3 }, { name: "Discard", detail: "Retain the reason and evidence. This candidate leaves the workflow." }],
    sample: "C-014 → WO-014\ndecision: proceed\nacceptance: retry safely\n\nC-015 → discarded\nreason: duplicate evidence" },
  { id: 3, name: "Prioritize work orders", owner: "Human · decision gate", mode: "human", description: "Compare two work orders. Set their relative priority and discard either one if it should stop.", input: "Two eligible work orders", output: "Priority verdict + discard decisions", variables: ["goal", "work_order_a", "work_order_b"],
    prompt: "Compare {{work_order_a}} and {{work_order_b}} for {{goal}}.\n\nPrioritize by {{criterion}}. Explain which should be implemented sooner, or mark equal priority. Lower priority alone is not a reason to discard.\n\nSeparately flag either work order for discard when it is invalid, duplicated, or out of scope. A discarded work order must not reach implementation. Preserve the verdict and rationale.",
    routes: [{ name: "Ranked and retained", detail: "The ordered queue feeds implementation.", next: 4 }, { name: "Discard A, B, or both", detail: "Discarded work orders leave the queue. Keep the decision reason." }],
    sample: "priority: A before B\ndiscard A: no\ndiscard B: no\nreason: stronger impact", preview: "priority" },
  { id: 4, name: "Implement", owner: "Coding agent", description: "Turn one work order into code, then run its linked lint, test, and build checks.", input: "Work order + any rework feedback", output: "Diff + lint, test, and build evidence", variables: ["work_order", "repository", "feedback", "checks"],
    prompt: "Implement {{work_order}} in {{repository}}.\n\nRead its evidence and acceptance criteria. If {{feedback}} is present, address every requested change and retain the work-order identity.\n\nMake a focused code change and add or update meaningful coverage. Run the linked checks in {{checks}}: lint, relevant tests, and builds. Capture commands, results, and logs against this revision. Return the diff and evidence for evaluation.",
    routes: [{ name: "Implementation ready", detail: "Code and check evidence travel together.", next: 5 }, { name: "Rework received", detail: "Use feedback from stage 5 or 6 to produce a new revision, then rerun checks." }],
    sample: "work order: WO-014\nrevision: example-02\nartifacts: diff, test, build\nfeedback: attached on rework" },
  { id: 5, name: "Evaluate checks", owner: "LLM · validation", description: "Judge lint, tests, and builds. Turn failures or missing evidence into implementation feedback.", input: "Diff + linked check results", output: "Validation verdict + actionable feedback", variables: ["work_order", "diff", "check_results"],
    prompt: "Evaluate {{check_results}} for the current {{diff}} and {{work_order}}.\n\nConfirm lint, linked tests, and required builds actually ran on this revision. A missing, stale, or failing result must not count as a pass.\n\nWhen checks fail, explain the failure and the correction needed, then return the work order to implementation. When all required checks pass, forward the implementation and evidence to quality grading.",
    routes: [{ name: "Required checks pass", detail: "Ready for evaluation of the actual solution.", next: 6 }, { name: "Checks fail or evidence is missing", detail: "Return the evidence and correction request.", next: 4, loop: true }],
    sample: "lint: pass\ntests: fail\nbuild: pass\nroute: back to stage 4", preview: "checks" },
  { id: 6, name: "Grade implementation", owner: "Human · decision gate", mode: "human", description: "Judge the quality of the implementation. The operator can review it personally or delegate to an LLM.", input: "Validated implementation + work order", output: "Accept or request reimplementation", variables: ["goal", "work_order", "diff", "check_results"],
    prompt: "Grade the actual implementation in {{diff}} against {{work_order}} and {{goal}}.\n\nCheck whether the original problem is solved, acceptance criteria are met, regression coverage is meaningful, and the change remains focused. Passing {{check_results}} alone does not establish quality.\n\nAccept only when the solution is ready for a pull request. Otherwise, give specific reimplementation instructions and return the same work order to stage 4.",
    routes: [{ name: "Accept implementation", detail: "Keep the judgment and checked revision.", next: 7 }, { name: "Request reimplementation", detail: "Send the judgment back with the work order.", next: 4, loop: true }],
    sample: "judgment: reimplement\nreason: no timeout coverage\nroute: back to stage 4", preview: "quality" },
  { id: 7, name: "Create pull request", owner: "Automation · final stage", description: "Package an accepted implementation and its evidence into a pull request.", input: "Accepted implementation + evidence", output: "Pull request ready for review", variables: ["work_order", "diff", "check_results", "quality_verdict"],
    prompt: "Create a pull request for the accepted implementation of {{work_order}}.\n\nDescribe the problem, summarize {{diff}}, and include source references, acceptance evidence, {{check_results}}, and {{quality_verdict}}.\n\nUse the exact revision accepted by quality review. If the implementation has changed since acceptance, return it for validation. Leave the pull request ready for repository review.",
    routes: [{ name: "Pull request created", detail: "The workflow ends with a reviewable change and its evidence." }, { name: "Revision changed after acceptance", detail: "Revalidate the changed implementation.", next: 5 }],
    sample: "title: Preserve retry state\nbody: problem + solution\nevidence: linked checks\nstate: ready for review", preview: "pr" }
];

const exampleOrders = {
  correctness: [
    { id: "WO-014", title: "Preserve work-order state when a retry fails", origin: "Sentry · example issue DT-142", text: "A failed retry can clear the active work order before the next attempt starts. The operator then loses the link between the failure and the work to recover.", impact: "Interrupted work cannot resume reliably.", scope: "Retry transition and its state persistence.", evidence: "Example trace: retry starts → write fails → active order is empty.", reference: "Sentry / DT-142 · retry trace", acceptance: "The original work order survives a failed retry and remains recoverable." },
    { id: "WO-021", title: "Explain why a candidate was discarded", origin: "recgo · example transcript, 04:32", text: "An operator reviewing the queue cannot tell whether a missing candidate was rejected, merged as a duplicate, or never generated.", impact: "Operators repeat investigations and lose decision context.", scope: "Discard rationale in the candidate history.", evidence: 'Example transcript: “Where did that candidate go? I need to see why we dropped it.”', reference: "recgo / operator-review · 04:32", acceptance: "Each discarded candidate displays the decision reason and source reference." }
  ],
  security: [
    { id: "WO-032", title: "Prevent access codes from appearing in logs", origin: "Code exploration · example finding", text: "The sample request logger retains a sensitive access-code field. A reader of application logs could recover credentials intended for a specific operator.", impact: "Sensitive access material may be exposed.", scope: "Redaction at the request logging boundary.", evidence: "Example inspection identifies the access-code field in the request log payload.", reference: "Example: request logging boundary", acceptance: "Sensitive fields are redacted and a regression test demonstrates it." },
    { id: "WO-033", title: "Reject expired campaign sessions consistently", origin: "Sentry · example issue DT-208", text: "The example trace shows a session-expiry check occurring after a protected resource has been read.", impact: "An expired session may retain resource access.", scope: "Session validation before resource loading.", evidence: "Example trace places resource loading before expiry validation.", reference: "Sentry / DT-208 · example trace", acceptance: "Expired sessions fail before any protected resource is loaded." }
  ],
  maintainability: [
    { id: "WO-045", title: "Centralize the work-order transition rules", origin: "Code exploration · example finding", text: "Several entry points repeat the same state-transition rules. A new outcome currently requires coordinated edits in multiple places.", impact: "Inconsistent transitions become more likely with each change.", scope: "One transition contract shared by callers.", evidence: "Example inspection finds the same allowed-transition list in multiple callers.", reference: "Example: duplicated transition rules", acceptance: "All callers use the same transition contract and preserve current behavior." },
    { id: "WO-046", title: "Make review feedback easier to trace", origin: "recgo · example transcript, 12:08", text: "The operator moves between several screens to reconstruct why a work order returned to implementation.", impact: "Review history is expensive to reconstruct.", scope: "A consistent feedback record across review stages.", evidence: 'Example transcript: “I want the original feedback next to the next attempt.”', reference: "recgo / workflow-review · 12:08", acceptance: "A reworked order retains its originating stage, rationale, and revision." }
  ]
};
const newPriority = () => ({ a: false, b: false, winner: "", reason: "", result: "" });
const newQuality = () => ({ feedback: "", result: "", error: "", checksFailed: false });
const drafts = Object.fromEntries(Object.entries(domains).map(([id, domain]) => [id, {
  goal: domain.goal, prompts: Object.fromEntries(stages.map(stage => [stage.id, stage.prompt.replace("{{criterion}}", domain.criterion)])),
  modes: { 3: "human", 6: "human" }, sources: { code: true, sentry: true, recgo: true },
  locations: Object.fromEntries(Object.entries(sources).map(([key, source]) => [key, source.location])),
  priority: newPriority(), quality: newQuality(), rework: null
}]));
let currentDomain = "correctness";
let currentStage = 1;
let currentView = "workflow";
let announceTimer;
const draft = () => drafts[currentDomain];
const anySource = () => Object.values(draft().sources).some(Boolean);

function announce(message) {
  const box = $("#announcement");
  clearTimeout(announceTimer);
  box.textContent = message;
  box.hidden = false;
  announceTimer = setTimeout(() => { box.hidden = true; }, 4500);
}
function navigate(view, stage) {
  const next = `#${view}${stage ? `/${stage}` : ""}`;
  if (location.hash === next) { renderRoute(); focusDestination(); }
  else location.hash = next;
}
function focusDestination() {
  const heading = currentView === "workflow" ? $("#stage-editor h2") : $(`#${currentView}-view h1`);
  heading.setAttribute("tabindex", "-1");
  focusHeading(heading);
}
function sourceSummary() {
  const selected = Object.keys(sources).filter(key => draft().sources[key]);
  $("#source-summary").textContent = selected.length ? selected.map(key => sources[key].name).join(" · ") : "No sources selected";
}
function renderRail() {
  const modes = draft().modes;
  const list = $("#stage-list");
  list.innerHTML = stages.map(stage => {
    const human = modes[stage.id] === "human";
    const owner = stage.mode ? (human ? "Human · decision gate" : "LLM · automated judgment") : stage.owner;
    return `<li><button class="stage-button" data-stage="${stage.id}" ${currentStage === stage.id ? 'aria-current="step"' : ""}><span class="stage-number">${stage.id}</span><span><span class="stage-name">${stage.name}</span><span class="stage-owner small${human ? " human" : ""}">${owner}</span></span></button></li>`;
  }).join("");
  const gates = [modes[3] === "human" && "priority", modes[6] === "human" && "implementation quality"].filter(Boolean);
  $("#gate-summary").textContent = gates.length ? gates.join(" + ") : "none · LLM judgments selected";
  if (matchMedia("(max-width: 760px)").matches) {
    list.scrollLeft = list.querySelector("[aria-current='step']").parentElement.offsetLeft - list.getBoundingClientRect().left;
  }
}
function modeControl(stage, prefix) {
  const current = draft().modes[stage];
  return `<fieldset class="mode-field"><legend>Who makes this decision?</legend><div class="segmented">${["human", "llm"].map(mode => `<label><input type="radio" name="${prefix}-mode" data-mode-stage="${stage}" value="${mode}" ${current === mode ? "checked" : ""}><span>${mode === "human" ? "Human judgment" : "LLM autograder"}</span></label>`).join("")}</div><p class="hint">${current === "human" ? "Pause here for your judgment. The prompt is your review rubric." : "An LLM uses this prompt to judge and route the result automatically."}</p></fieldset>`;
}
function sourceControls() {
  return `<fieldset class="source-field"><legend>Candidate sources</legend><p class="hint">Combine inputs. Every candidate keeps a link to its original evidence.</p>${Object.entries(sources).map(([key, source]) => `<div class="source-choice"><label><input type="checkbox" data-source="${key}" ${draft().sources[key] ? "checked" : ""}><span>${source.name}<small>${source.description}</small></span></label></div>`).join("")}<p id="source-error" class="field-error" ${anySource() ? "hidden" : ""}>Select at least one source for candidate intake.</p></fieldset><details class="source-settings"><summary>Source locations <span class="hint">· example references</span></summary>${Object.entries(sources).map(([key, source]) => `<div class="source-location"><label class="small" for="source-${key}">${source.label}</label><input id="source-${key}" class="mono" data-location="${key}" value="${esc(draft().locations[key])}"></div>`).join("")}</details>`;
}
const contextNotes = { 1: "One domain can combine several sources. Intake normalizes them before filtering.", 2: "Keep discarded candidates visible in history, with a reason. Only eligible work orders enter the tournament.", 4: "Every rework repeats implementation and all linked checks on a new revision." };
function renderStage() {
  const stage = stages[currentStage - 1];
  const rework = draft().rework;
  renderRail();
  $("#stage-editor").innerHTML = `<h2>${stage.name}</h2><p class="stage-description soft">${stage.description}</p>
    ${stage.id === 1 ? sourceControls() : ""}
    <dl class="contract-io"><div><dt class="small">Input</dt><dd>${stage.input}</dd></div><div><dt class="small">Output</dt><dd>${stage.output}</dd></div></dl>
    ${stage.mode ? modeControl(stage.id, "workflow") : ""}
    ${stage.id === 4 && rework ? note(`Returned from ${esc(rework.from)} · ${esc(rework.order)}`, esc(rework.text), '<p class="hint">This feedback is included with the next implementation attempt.</p>') : ""}
    <label class="prompt-label" for="stage-prompt">${stage.mode ? "Judgment prompt / rubric" : "Stage prompt"}</label>
    <textarea id="stage-prompt" class="prompt-editor mono" spellcheck="false" aria-describedby="prompt-hint">${esc(draft().prompts[stage.id])}</textarea>
    <div id="prompt-hint" class="variables"><span class="small">Available context</span>${stage.variables.map(name => `<code>{{${name}}}</code>`).join("")}</div>
    <div class="editor-actions row"><button class="button quiet" data-action="reset-prompt">Reset prompt</button>${stage.id < 7 ? `<button class="button secondary" data-stage="${stage.id + 1}">Next step ${arrow}</button>` : '<button class="button secondary" data-action="pr-preview">Preview pull request</button>'}</div>`;
  const previewLabel = { priority: "Open priority review", quality: "Open implementation review", checks: "Try a failed-check loop", pr: "Preview pull request" }[stage.preview];
  $("#stage-context").innerHTML = `<div><h3>Where the work goes</h3>${stage.routes.map(route => `<div class="route"><strong>${route.name}</strong><p class="hint">${route.detail}</p>${route.next ? `<button data-stage="${route.next}">${route.loop ? "Return to" : "Continue to"} ${route.next}. ${stages[route.next - 1].name}</button>` : ""}</div>`).join("")}</div>
    <div class="context-section"><h3>Output preview</h3><span class="small">Illustrative · no live execution</span><pre class="sample-output wrap">${esc(stage.sample)}</pre>${stage.preview ? `<button class="context-link" data-action="preview-${stage.preview}">${previewLabel} ${arrow}</button>` : `<p class="hint">${contextNotes[stage.id]}</p>`}
    ${stage.id === 3 ? '<p class="hint" style="margin-top:18px">Human review keeps priority and discard in the same decision, with separate controls.</p>' : ""}</div>`;
}
function renderOrder(order, side) {
  const discarded = draft().priority[side];
  return `<article class="work-order card${discarded ? " is-discarded" : ""}" id="order-${side}"><header class="order-header"><span class="order-letter">${side.toUpperCase()}</span><code class="muted">${order.id}</code></header><div class="order-content"><div class="small">${order.origin}</div><h2>${order.title}</h2><p class="soft">${order.text}</p><dl><dt class="muted">Impact</dt><dd>${order.impact}</dd><dt class="muted">Scope</dt><dd>${order.scope}</dd><dt class="muted">Acceptance</dt><dd>${order.acceptance}</dd></dl><div class="evidence"><h3>Source evidence</h3><p class="hint">${esc(order.evidence)}</p><p class="hint"><code>${order.reference}</code></p></div><div class="discard-control"><input type="checkbox" id="discard-${side}" data-discard="${side}" ${discarded ? "checked" : ""}><label for="discard-${side}">Discard this work order<small>Remove ${order.id} from the workflow. It will not reach implementation.</small></label></div></div></article>`;
}
function renderPriority() {
  const state = draft().priority;
  const orders = exampleOrders[currentDomain];
  const domain = domains[currentDomain];
  const human = draft().modes[3] === "human";
  $("#priority-view").innerHTML = `${pageHeading("Which work order matters more?", `Compare within ${esc(domain.name.toLowerCase())}. A lower priority work order can still proceed.`, '<button class="button secondary" data-stage="3">Edit judgment prompt</button>')}
    <div class="review-context card">${tag(`Step 3 · ${human ? "Human gate" : "LLM judgment"}`)}<span>${esc(domain.criterion)}</span></div>
    ${human ? "" : note("LLM judgment is selected", "The configured prompt would make this decision automatically. The controls below rehearse its output.")}
    <div class="comparison">${renderOrder(orders[0], "a")}${renderOrder(orders[1], "b")}</div>
    <section class="decision-area card" ${state.result ? "hidden" : ""}><h2>Record one decision</h2><p class="hint">Prioritize the retained work orders. Use the discard controls above only when work should stop.</p><div class="decision-grid"><div id="priority-options"></div><div><label for="priority-reason">Decision reason <span class="hint">· required</span></label><textarea id="priority-reason" placeholder="What evidence makes one more important, or justifies discarding it?">${esc(state.reason)}</textarea></div></div><p class="field-error" id="priority-error" hidden></p><div class="decision-actions row"><span id="priority-consequence" class="hint"></span><button id="record-priority" data-action="record-priority" class="button primary">Record decision ${arrow}</button></div></section>
    ${state.result ? `<section class="review-result row"><div><h2>Decision recorded in this sketch</h2><p>${esc(state.result)}</p><p class="hint">Reason: ${esc(state.reason)}</p></div><button class="button secondary" data-action="reset-priority">Reset sample pair</button></section>` : ""}`;
  updatePriorityOptions();
  if (state.result) document.querySelectorAll("[data-discard]").forEach(input => { input.disabled = true; });
}
function updatePriorityOptions() {
  const state = draft().priority;
  const anyDiscard = state.a || state.b;
  if (!$("#priority-options")) return;
  $("#priority-options").innerHTML = anyDiscard ? `<p class="feedback-note callout">${state.a && state.b ? "Both work orders will be discarded. Neither will enter implementation." : `Discard ${state.a ? "A" : "B"}; retain ${state.a ? "B" : "A"} in the work queue.`}</p>` : `<fieldset class="mode-field"><legend>Relative priority</legend><div class="decision-options">${[["a", "A first"], ["b", "B first"], ["tie", "Equal priority"]].map(([value, label]) => `<label><input type="radio" name="priority-winner" value="${value}" ${state.winner === value ? "checked" : ""}>${label}</label>`).join("")}</div></fieldset>`;
  $("#priority-consequence").textContent = anyDiscard ? "Discarded work orders stop here. Your reason stays attached to the decision." : "Both work orders remain eligible. The verdict changes their order in the queue.";
}
function qualityRubric() {
  const rows = [["Original problem addressed", "Pass", "pass"], ["Acceptance criteria met", "Partial"], ["Regression coverage", "Needs work"], ["Change stays focused", "Pass", "pass"]];
  return `<table class="rubric"><caption>Example quality assessment</caption><tbody>${rows.map(([name, verdict, kind]) => `<tr><th scope="row">${name}</th><td>${tag(verdict, kind)}</td></tr>`).join("")}</tbody></table>`;
}
function renderQuality() {
  const state = draft().quality;
  const failed = state.checksFailed;
  const accepted = state.result === "accepted";
  const order = exampleOrders[currentDomain][0];
  const human = draft().modes[6] === "human";
  const sampleDiff = currentDomain === "correctness" ? '<span class="neutral">  def retry(work_order):</span><span class="removed">-     clear_active_work_order()</span><span class="neutral">      result = attempt(work_order)</span><span class="added">+     if result.succeeded:</span><span class="added">+         clear_active_work_order()</span><span class="neutral">      return result</span>' : `<span class="neutral"># Illustrative implementation excerpt</span><span class="removed">- perform_operation(context)</span><span class="added">+ validate_context(context)</span><span class="added">+ perform_operation(context)</span>`;
  const check = (name, ok) => `<li><code>${name}</code>${tag(ok ? "Passed" : "Failed", ok ? "pass" : "fail")}</li>`;
  $("#quality-view").innerHTML = `${pageHeading("Is the implementation good enough?", "Inspect the solution, make a judgment, and send specific feedback back into implementation.", '<button class="button secondary" data-stage="6">Edit grading prompt</button>')}<div class="review-context card">${tag(`Step ${failed ? "5 · Check failure" : `6 · ${human ? "Human gate" : "LLM autograder"}`}`)}<code>${order.id} · example revision 02</code><span class="hint">All evidence below is illustrative</span></div>
    <div class="quality-layout"><section class="implementation card"><h2>${order.title}</h2><p class="hint">Acceptance: ${order.acceptance}</p><ul class="check-list">${check("Lint", true)}${check("Linked tests", !failed)}${check("Build", true)}</ul><h3>Implementation diff <span class="hint">· illustrative excerpt</span></h3><pre class="diff">${sampleDiff}</pre><details><summary>Check evidence and source references</summary><pre class="wrap">Sample evidence for ${order.id}, revision 02.\n\nLint: exit 0\nLinked regression tests: ${failed ? "exit 1 — recovery path assertion failed" : "exit 0"}\nBuild: exit 0\n\nOrigin: ${order.reference}\n\nThese results are fixtures for reviewing the interface.\nNo commands were executed by this sketch.</pre></details><div class="editor-actions row"><button class="context-link" data-action="toggle-check-failure">${failed ? "Restore passing sample checks" : "Try a failed-check scenario"}</button></div></section>
    <section class="quality-decision card">${modeControl(6, "review")}<h2>${failed ? "Checks need attention" : "Implementation judgment"}</h2><p class="hint">${failed ? "This revision cannot reach quality approval. Send the failed check and a correction request back to implementation." : "Passing checks establish validation. This decision evaluates whether the solution actually meets the goal."}</p>${failed ? note("Linked tests failed", "The recovery path assertion failed. Check evaluation returns this work order to stage 4.") : qualityRubric()}
    ${state.result ? `${note(accepted ? "Implementation accepted" : "Pull request preview created", accepted ? "This sample revision can proceed to pull request creation." : "Example PR · implementation, original source, check evidence, and quality judgment are attached. Nothing was published.")}<button class="button primary" data-action="${accepted ? "create-pr" : "reset-quality"}">${accepted ? "Create pull request preview" : "Reset implementation example"} ${arrow}</button>` : `<label for="quality-feedback">${human || failed ? "Your judgment / reimplementation instructions" : "Autograder rationale preview"}</label><textarea id="quality-feedback" placeholder="Explain what passes, or what the next implementation must change…">${esc(state.feedback)}</textarea>${state.error ? `<p class="field-error" role="alert">${state.error}</p>` : ""}<div class="quality-actions">${failed ? '<button class="button primary" data-action="return-checks">Return to implementation</button>' : human ? '<button class="button danger" data-action="request-rework">Request reimplementation</button><button class="button primary" data-action="accept-quality">Accept implementation</button>' : '<button class="button primary" data-action="simulate-grader">Preview autograder decision</button>'}</div><p class="hint" style="margin-top:14px">${human ? "Write a reason for either decision. Reimplementation returns to step 4 and repeats validation." : "The sample autograder requests reimplementation for incomplete regression coverage."}</p>`}</section></div>`;
}
const viewTitles = { workflow: "Workflow definition", priority: "Priority review", quality: "Implementation review" };
function renderRoute() {
  const match = location.hash.match(/^#(runs|workflow|priority|quality)(?:\/([1-7]))?$/);
  currentView = match ? match[1] : "runs";
  if (match?.[2]) currentStage = Number(match[2]);
  const runs = currentView === "runs";
  for (const link of document.querySelectorAll("[data-view]")) {
    const view = link.dataset.view;
    $(`#${view}-view`).hidden = view !== currentView;
    if (view === currentView) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  $("#domain-goal").value = draft().goal;
  $(".domain-bar").hidden = runs;
  $(".sketch-label").textContent = runs ? "Recorded data · read-only snapshot" : "HTML sketch · Sample data";
  $(".view-note").textContent = runs ? "Other tabs: interactive sketch" : "Changes stay in this tab";
  sourceSummary();
  if (runs) window.renderRunEvidence();
  if (currentView === "workflow") { renderStage(); window.renderHarnessPlan(); }
  if (currentView === "priority") renderPriority();
  if (currentView === "quality") renderQuality();
  document.title = runs ? "Recorded runs · Data tournaments" : `${domains[currentDomain].name} · ${viewTitles[currentView]}`;
}
function returnToImplementation(from, text) {
  draft().rework = { from, text, order: exampleOrders[currentDomain][0].id };
  draft().quality.result = "";
  navigate("workflow", 4);
  announce("Sample work order returned to implementation with feedback attached.");
}
function recordPriority() {
  const state = draft().priority;
  const error = $("#priority-error");
  const noReason = !state.reason.trim();
  if (noReason || (!state.a && !state.b && !state.winner)) {
    error.hidden = false;
    error.textContent = noReason ? "Add a decision reason before recording this judgment." : "Select A first, B first, or equal priority.";
    if (noReason) $("#priority-reason").focus();
    return;
  }
  const [a, b] = exampleOrders[currentDomain];
  state.result = state.a && state.b ? `${a.id} and ${b.id} discarded. Neither progresses.` : state.a ? `${a.id} discarded. ${b.id} stays in the queue.` : state.b ? `${b.id} discarded. ${a.id} stays in the queue.` : state.winner === "tie" ? `${a.id} and ${b.id} have equal priority. Both stay in the queue.` : `${state.winner === "a" ? a.id : b.id} ranks ahead of ${state.winner === "a" ? b.id : a.id}. Both stay in the queue.`;
  renderPriority();
  announce("Sample priority decision recorded.");
}
function exportDefinition() {
  if (!anySource()) {
    navigate("workflow", 1);
    announce("Select at least one source before exporting the definition.");
    return;
  }
  downloadJSON(`${currentDomain}-workflow-sketch.json`, { sketch: true, domain: currentDomain, goal: draft().goal, sources: Object.entries(sources).filter(([key]) => draft().sources[key]).map(([key, source]) => ({ kind: key, name: source.name, reference: draft().locations[key] })), stages: stages.map(stage => ({ step: stage.id, name: stage.name, owner: draft().modes[stage.id] || stage.owner, prompt: draft().prompts[stage.id], routes: stage.routes })) });
  announce("Sketch definition exported. No workflow has been started.");
}

document.addEventListener("input", event => {
  const target = event.target;
  if (target.id === "domain-goal") draft().goal = target.value;
  if (target.id === "stage-prompt") draft().prompts[currentStage] = target.value;
  if (target.id === "priority-reason") draft().priority.reason = target.value;
  if (target.id === "quality-feedback") { draft().quality.feedback = target.value; draft().quality.error = ""; }
  if (target.dataset.location) draft().locations[target.dataset.location] = target.value;
});
document.addEventListener("change", event => {
  const target = event.target;
  if (target.id === "domain") { currentDomain = target.value; currentStage = 1; navigate("workflow", 1); announce(`Opened ${domains[currentDomain].name}.`); }
  if (target.dataset.source) {
    draft().sources[target.dataset.source] = target.checked;
    $("#source-error").hidden = anySource();
    sourceSummary();
  }
  if (target.dataset.modeStage) {
    const stage = target.dataset.modeStage;
    draft().modes[stage] = target.value;
    renderRoute();
    $(`input[data-mode-stage="${stage}"][value="${target.value}"]`)?.focus();
    announce(target.value === "human" ? "This stage will wait for human judgment." : "This stage is set to LLM judgment in the sketch.");
  }
  if (target.dataset.discard) {
    draft().priority[target.dataset.discard] = target.checked;
    $(`#order-${target.dataset.discard}`).classList.toggle("is-discarded", target.checked);
    updatePriorityOptions();
  }
  if (target.name === "priority-winner") draft().priority.winner = target.value;
});
document.addEventListener("click", event => {
  const stageButton = event.target.closest("[data-stage]");
  if (stageButton) { navigate("workflow", Number(stageButton.dataset.stage)); return; }
  const target = event.target.closest("[data-action], #download");
  if (!target) return;
  const action = target.dataset.action;
  const quality = draft().quality;
  if (target.id === "download") exportDefinition();
  if (action === "reset-prompt") { draft().prompts[currentStage] = stages[currentStage - 1].prompt.replace("{{criterion}}", domains[currentDomain].criterion); renderStage(); announce("This stage's prompt was reset to the example."); }
  if (action === "preview-priority") navigate("priority");
  if (action === "preview-quality") navigate("quality");
  if (action === "preview-checks") { quality.checksFailed = true; quality.result = ""; navigate("quality"); }
  if (action === "preview-pr" || action === "pr-preview") { navigate("quality"); announce("Accept the sample implementation to preview its pull request."); }
  if (action === "record-priority") recordPriority();
  if (action === "reset-priority") { draft().priority = newPriority(); renderPriority(); }
  if (action === "toggle-check-failure") { quality.checksFailed = !quality.checksFailed; quality.result = ""; renderQuality(); }
  if (action === "return-checks") returnToImplementation("check evaluation", "The linked regression test failed: recovery path assertion. Correct the implementation and rerun lint, linked tests, and build on the new revision." + (quality.feedback.trim() ? `\n\nOperator notes: ${quality.feedback.trim()}` : ""));
  if (action === "request-rework" || action === "accept-quality") {
    if (!quality.feedback.trim()) { quality.error = "Add your judgment so the work order carries a clear reason."; renderQuality(); $("#quality-feedback").focus(); return; }
    if (action === "request-rework") returnToImplementation("implementation quality", quality.feedback);
    else { quality.result = "accepted"; renderQuality(); announce("Sample implementation accepted. Pull request preview is ready."); }
  }
  if (action === "simulate-grader") returnToImplementation("LLM quality grading", "Sample autograder: the change addresses the main path, but regression coverage does not establish the acceptance criteria. Add failure-path coverage, address any uncovered behavior, and rerun all linked checks.");
  if (action === "create-pr") { quality.result = "pr"; renderQuality(); announce("Pull request preview created locally. Nothing was published."); }
  if (action === "reset-quality") { draft().quality = newQuality(); renderQuality(); }
});
window.addEventListener("hashchange", () => { renderRoute(); focusDestination(); });
renderRoute();
