/* Read-only presentation of existing run records. No mutation or model calls. $, esc, tag, options, link, and pageHeading come from control-pane.js. */
(() => {
  "use strict";
  const data = window.RUN_EVIDENCE;
  const campaigns = {
    sep04: ["Unity Explorer · September 4", "18 validated lanes. The current union is still waiting for checks.", "Union revision 2 has 18 lanes. Both artifact-parity and executed-union-validation are waiting. No ship approval is recorded here."],
    aug27: ["Unity Explorer · August 27 signal window", "5 validated lanes, 3 requiring human disposition, 2 excluded for wrong repository.", "No union has been assembled. Passing test counts do not make an excluded or exhausted lane a publish candidate."],
    sdk: ["JS SDK Toolchain · September 5", "Work orders have been ranked. The campaign is authoring improvements.", "The manual lane ledger still shows candidates and no recorded validation. Automation status and manual evidence are separate records."]
  };
  const state = { section: "campaigns", campaign: "sep04", lane: "audiosource-restart-on-volume-change", domain: "js-sdk-toolchain-improvements-sep05-review", judgment: 0 };
  const date = value => new Date(value).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }) + " UTC";
  const campaign = () => data.campaigns.find(c => c.key === state.campaign);
  const currentLane = () => campaign().lanes.find(l => l.slug === state.lane) || campaign().lanes[0];
  const judgments = () => data.judgments.filter(j => j.trace.domainName === state.domain);
  const noGo = lane => lane.state.startsWith("no_go");
  const verdictName = value => ({ "a-wins":"A wins", "b-wins":"B wins", "a-clearly-better":"A clearly better", "b-clearly-better":"B clearly better", "a-marginally-better":"A marginally better", "b-marginally-better":"B marginally better", "tie-both-strong":"Tie · both strong", "tie-both-weak":"Tie · both weak", "discard-a":"Discard A", "discard-b":"Discard B" })[value] || value;

  function campaignView() {
    const c = campaign();
    const l = currentLane();
    const validated = c.lanes.filter(lane => lane.state === "confirmed_validated").length;
    const excluded = c.lanes.filter(noGo).length;
    const [, outcome, outcomeDetail] = campaigns[c.key] || campaigns.sdk;
    return `<div class="record-filters card"><div><label for="record-campaign">Campaign</label><select id="record-campaign">${options(data.campaigns.map(c => [c.key, campaigns[c.key]?.[0]]), state.campaign)}</select></div><div><label for="record-lane">Implementation lane</label><select id="record-lane">${options(c.lanes.map(lane => [lane.slug, lane.title]), l.slug)}</select></div></div>
      <div class="record-overview hint"><span>${c.lanes.length} recorded lanes</span><span>${validated} confirmed & validated</span>${excluded?`<span>${excluded} excluded</span>`:""}<span>${link(c.url,"Open original campaign")}</span></div>
      <div class="record-outcome callout"><h2>${outcome}</h2><p>${outcomeDetail}</p></div>
      <div class="quality-layout record-layout"><article class="implementation card"><h2>${esc(l.title)}</h2><p class="record-id small mono">${esc(l.slug)}</p><div class="record-status">${tag(esc(l.state || "State unavailable"), noGo(l) ? "fail" : l.state === "confirmed_validated" ? "pass" : "")}<span>${esc(l.statusText.replace(/Observed evidence.*$/, ""))}</span></div>
        <h3>Recorded root cause</h3>${l.detailIncluded && l.rootCause ? `<p class="prose">${esc(l.rootCause.slice(0,680))}${l.rootCause.length>680?"…":""}</p>${l.rootCause.length>680?`<details><summary>Read the complete root-cause record</summary><p class="prose">${esc(l.rootCause)}</p></details>`:""}` : `<p class="prose">${l.detailIncluded?"No root-cause text is recorded in this ledger row.":"This snapshot includes the lane status and check summary. Open the original campaign for the full evidence."}</p>`}
        <h3 class="record-subheading">Validation evidence</h3><div class="record-validation"><code>${esc(l.validation && l.validation!=="—"?l.validation:"No validation result recorded")}</code></div><p class="hint">Exact ledger notation. RED 0/0 means no RED tests are recorded; it is not a failing-before-fix proof.</p>
        ${l.gates.length?`<details class="record-detail"><summary>Recorded gate evidence · ${l.gates.length}</summary>${l.gates.map(g=>`<p class="prose">${esc(g.text)}</p>`).join("")}</details>`:""}
        <p class="record-source hint">${link(`${c.url}#finding-${l.slug}`,"View this finding in the source ledger")}</p>
      </article><section class="quality-decision card"><h2>Implementation review history</h2><p class="hint">Recorded reviewer output, in revision order. Missing attribution and feedback stay visible.</p>
        ${l.reviews.length ? `<ol class="record-timeline">${[...l.reviews].reverse().map(r=>`<li><div class="record-review-heading row"><strong>${esc(r.cohort.replace(/\s+(PASS|FAIL)\s+/," · "))}</strong>${tag(esc(r.verdict), r.verdict === "PASS" ? "pass" : "fail")}</div>${r.verdict==='FAIL'?`<p class="record-blocker">${esc(r.paragraphs[0] || "No blocker text recorded.")}</p>`:'<p class="hint">No blocker text recorded with this verdict.</p>'}<details><summary>Reviewer and provenance</summary><p class="prose">${esc(r.text)}</p><p class="hint">Source record: ${esc(r.id)}. A missing historical reviewer remains unattributed.</p></details>${r.verdict==='FAIL'?`<button class="context-link experiment-from-review" data-experiment-review="${esc(r.id)}">Use this failure in an experiment</button><p class="hint">Copies evidence into a local workflow-change draft; does not rerun this work order.</p>`:""}</li>`).join("")}</ol>`:`<p class="record-empty soft">${l.detailIncluded?"No implementation quality verdict is recorded for this lane in the captured ledger.":"Review details for this lane are not included in this compact snapshot. Open the source campaign to inspect them."}</p>`}
      </section></div>
      <details class="record-provenance"><summary>Campaign provenance, actual contract, and snapshot limits</summary><p class="prose">${esc(c.header)}</p><p class="prose">Ledger stage summary: ${esc(c.stages)}</p><p class="prose">Automation status at capture: ${esc(c.automation)}</p><p class="prose">${esc(c.union)}</p><p class="hint">Historical campaign imports reconstruct observations from artifacts. Import dates are not execution dates. This snapshot does not contain raw diffs or PR publication evidence. No recgo run evidence was found in these selected records.</p>${c.contract?`<details class="record-detail"><summary>Read the actual recorded lane contract</summary><pre class="record-contract wrap">${esc(c.contract)}</pre></details>`:""}</details>`;
  }

  function orderCard(input, side) {
    const goal = input.body.match(/## Goal\s+([\s\S]*?)(?:\n## |$)/)?.[1]?.trim();
    return `<article class="work-order card"><header class="order-header"><span class="order-letter">${side}</span></header><div class="order-content"><h2>${esc(input.title)}</h2><p class="soft">${esc(goal || input.body.slice(0,480))}${!goal&&input.body.length>480?"…":""}</p><div class="evidence"><p class="hint"><code>${esc(input.source_ref || "No source reference recorded")}</code></p></div><details><summary>Read the complete saved work order</summary><pre class="record-contract wrap">${esc(input.body)}</pre></details></div></article>`;
  }
  function judgmentView() {
    const list = judgments();
    const j = list[state.judgment] || list[0];
    const rater = j.rater.userId || j.rater.model || "Unattributed";
    return `<div class="record-filters card"><div><label for="record-domain">Judgment domain</label><select id="record-domain">${options(Object.keys(data.domainCounts).map(domain => [domain, domain]), state.domain)}</select></div><div><label for="record-judgment">Saved comparison</label><select id="record-judgment">${options(list.map((record, i) => [String(i), `${record.trace.label} · ${verdictName(record.judgement.verdict)} · ${record.createdAt.slice(0,10)}`]), String(state.judgment))}</select></div></div>
      <div class="record-overview hint"><span>${list.length} selected comparisons from ${data.domainCounts[state.domain]} saved judgments</span><span>${link(`${data.appBase}/results?domain=${encodeURIComponent(state.domain)}`,"Open original results")}</span></div>
      <div class="record-outcome callout"><h2>${esc(verdictName(j.judgement.verdict))}</h2><p>${esc(j.rater.type)} judgment by ${esc(rater)} · ${date(j.createdAt)} · confidence: ${esc(j.judgement.confidence || "not recorded")}</p><p><strong>Reason:</strong> ${esc(j.judgement.rationale || "No rationale was saved with this judgment.")}</p></div>
      <div class="comparison">${orderCard(j.trace.input_a,"A")}${orderCard(j.trace.input_b,"B")}</div>
      <div class="record-provenance"><p class="hint">These are the saved candidate texts, not independently verified findings. This priority record is separate from the campaign implementation histories. No cross-run relationship is assumed.</p><p class="record-id small mono">Rating ${esc(j.ratingId)} · match ${j.trace.matchId}</p></div>`;
  }

  window.renderRunEvidence = () => {
    if (!data) {
      $("#runs-view").innerHTML = pageHeading("Recorded runs", "No recorded run snapshot is bundled with this copy. Provide run-data.js (window.RUN_EVIDENCE, with appBase set to your deployment's URL) to see actual runs here.", "");
      return;
    }
    $("#runs-view").innerHTML = `${pageHeading("Recorded runs", "Actual candidates, human decisions, and implementation reviews from your run history.", `<a class="button secondary" href="${esc(data.appBase)}/campaigns" target="_blank" rel="noopener noreferrer">Open live application</a>`)}
      <div class="record-toolbar row"><div class="record-sections" aria-label="Recorded evidence sections"><button data-record-section="campaigns" aria-pressed="${state.section==='campaigns'}">Campaign execution</button><button data-record-section="judgments" aria-pressed="${state.section==='judgments'}">Saved priority judgments</button></div><span class="hint">Snapshot: ${date(data.capturedAt)}</span></div>
      ${state.section==='campaigns'?campaignView():judgmentView()}
      <footer class="record-footer small"><span>Read-only evidence · no decisions or runs are changed</span><details><summary>Snapshot sources</summary>${data.provenance.map(p=>`<p>${link(p.url,p.url)}<br><code>${esc(p.sha256)}</code></p>`).join("")}<p>Includes ${data.campaigns.length} campaign ledgers and ${data.judgments.length} selected comparisons from ${data.judgmentCount} exported judgments. Detail is included for the first two lanes of each campaign; other lanes retain their exact status and validation summary.</p></details></footer>`;
  };
  document.addEventListener("click", event => {
    const experiment = event.target.closest("[data-experiment-review]");
    if (experiment) {
      const c = campaign();
      const lane = currentLane();
      const review = lane.reviews.find(r => r.id === experiment.dataset.experimentReview);
      window.seedHarnessExperiment({ campaign: c.name, lane: lane.slug, laneTitle: lane.title, review,
        validation: lane.validation, capturedAt: data.capturedAt, url: `${c.url}#${review.id}`,
        sourceDigest: data.provenance.find(source => source.url === c.url)?.sha256 || null });
      return;
    }
    const button = event.target.closest("[data-record-section]");
    if (!button) return;
    state.section = button.dataset.recordSection;
    window.renderRunEvidence();
    $(`[data-record-section="${state.section}"]`).focus();
  });
  document.addEventListener("change", event => {
    const target = event.target;
    if (!target.id.startsWith("record-")) return;
    if (target.id === "record-campaign") { state.campaign=target.value; state.lane=campaign().lanes[0].slug; }
    if (target.id === "record-lane") state.lane=target.value;
    if (target.id === "record-domain") { state.domain=target.value; state.judgment=0; }
    if (target.id === "record-judgment") state.judgment=Number(target.value);
    window.renderRunEvidence();
    document.getElementById(target.id).focus();
  });
})();
