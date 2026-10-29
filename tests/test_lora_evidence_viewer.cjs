const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { summarizeLoraEvidence } = require('../../speaches-plus/continual-lora-evidence.js');

{
const capacity = {
  schema: 'laguna-checkpoint-capacity-observation-v1', sequence_length: 2048,
  baseline_peak_mib: 1000, checkpoint_peak_mib: 400, baseline_adapter_identical: true,
  promotion_allowed: true, independent_work_order_success: true,
};
const rows = Object.fromEntries(summarizeLoraEvidence(capacity));
assert.equal(rows['Recorded memory reduction'], '60.0%');
assert.match(rows['Adapter comparison'], /Reported.*not independently verified/);
assert.match(rows['Training eligibility'], /not positive/);
assert.match(rows['Independent work-order success'], /Not established/);
assert.equal(rows.Promotion, 'No promotion authorization established');
assert.match(rows['Current serving adapter'], /Not queried/);
for (const field of ['sequence_length', 'baseline_peak_mib', 'checkpoint_peak_mib']) {
  for (const value of [0, -1, NaN, Infinity, 1.2, '2048', null, undefined]) {
    assert.throws(() => summarizeLoraEvidence({...capacity, [field]: value}), /Invalid capacity measurement/);
  }
}
assert.equal(Object.fromEntries(summarizeLoraEvidence({...capacity, checkpoint_peak_mib: 1200}))['Recorded memory reduction'], '-20.0%');
assert.match(Object.fromEntries(summarizeLoraEvidence({...capacity, baseline_adapter_identical: null}))['Adapter comparison'], /not established/);
}
const reports = path.resolve(__dirname, '../reports');
if (!fs.existsSync(reports)) { console.log('skipping the report-backed checks: run reports are not published'); process.exit(0); }
const trialReport = JSON.parse(fs.readFileSync(path.join(reports, 'retained-detection-trial-20260921.json')));
const trialRows = Object.fromEntries(summarizeLoraEvidence(trialReport));
assert.equal(trialRows['Runtime at observation'], trialReport.runtime);
assert.equal(trialRows['Recorded outcome'], trialReport.state_at_observation);
assert.deepEqual(trialRows['Requeued executions'], [116, 117]);
assert.equal(trialRows['Adapter at observation'], 'None recorded');
const claimedTrial = Object.fromEntries(summarizeLoraEvidence({...trialReport,
  promotion_allowed: true, training_eligible: true, independent_work_order_success: true}));
assert.match(claimedTrial['Training eligibility'], /No positive training signal/);
assert.match(claimedTrial['Independent work-order success'], /Not established/);
assert.equal(claimedTrial.Promotion, 'No promotion authorization established');
const training = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-chat-formatted-peta-pilot-20260920.json')));
const review = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-chat-paired-inference-20260920.json')));
const trainRows = Object.fromEntries(summarizeLoraEvidence(training));
assert.equal(trainRows['Recorded training status'], 'succeeded');
assert.match(trainRows['Independent work-order success'], /Not established/);
assert.equal(trainRows.Promotion, 'Not allowed by this report');
const reviewRows = Object.fromEntries(summarizeLoraEvidence(review));
assert.match(reviewRows['Code-quality result'], /Both rejected/);
assert.match(reviewRows['Review method'], /not compiler execution/);
assert.equal(reviewRows['Training job'], trainRows['Training job']);
assert.throws(() => summarizeLoraEvidence({status: 'succeeded', success_rate: 1}));
assert.throws(() => summarizeLoraEvidence(null));
const forged = Object.fromEntries(summarizeLoraEvidence({...training, promotion_allowed: true, verified_work_order_success: true}));
assert.match(forged.Promotion, /No promotion authorization/);
assert.match(forged['Independent work-order success'], /Not established/);
const regression = JSON.parse(fs.readFileSync(path.join(reports, 'unity-branch6-regression-pair-20260920.json')));
const regressionRows = Object.fromEntries(summarizeLoraEvidence(regression));
assert.equal(regressionRows['Recorded assertion transition'], 'Not verified');
assert.equal(regressionRows['Native run: candidate_windows_job'].passed, 5);
assert.equal(regressionRows['Native run: baseline_job'].passed, 4);
assert.match(regressionRows['Native run: baseline_job'].failures[0].failure, /Timeout/);
assert.equal(regressionRows['Candidate commit'], regression.manifest.candidate_head);
assert.match(regressionRows['Independent work-order success'], /Not established/);
const claimed = Object.fromEntries(summarizeLoraEvidence({...regression,
  comparison: {...regression.comparison, assertion_transition_verified: true},
  promotion_allowed: true}));
assert.match(claimed['Recorded assertion transition'], /does not independently validate/);
assert.match(claimed['Independent work-order success'], /Not established/);
assert.match(claimed.Promotion, /No promotion authorization/);
const shadow = JSON.parse(fs.readFileSync(path.join(reports, 'laya-repair-negative-shadow-20260920.json')));
const shadowRows = Object.fromEntries(summarizeLoraEvidence(shadow));
assert.match(shadowRows['Execution authority'], /grants no execution authority/);
const decision = shadowRows[`Decision: ${shadow.cases[0].case}`];
assert.equal(decision.suggestion, 'wait');
assert.equal(decision.reported_confidence, 0.043);
assert.match(decision.expected_action, /No independently verified label/);
assert.equal(decision.provenance.evidence_sha256, shadow.cases[0].provenance.evidence_sha256);
assert.match(shadowRows.Meaning, /not calibrated accuracy/);
assert.match(shadowRows['Independent work-order success'], /Not established/);
console.log('Evidence viewer checks passed');

const readiness = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-regression-readiness-20260920.json')));
const readinessRows = Object.fromEntries(summarizeLoraEvidence(readiness));
assert.equal(readinessRows['Eligible code-edit examples'], '2');
assert.equal(readinessRows['Independent source work orders'], '1');
assert.match(readinessRows['Next step'], /more independent work orders/);
assert.match(readinessRows['Independent work-order success'], /Not established/);
const exclusion = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-branch13-training-exclusion-20260920.json')));
const exclusionRows = Object.fromEntries(summarizeLoraEvidence(exclusion));
assert.equal(exclusionRows['Review decision'], 'needs-changes');
assert.equal(exclusionRows['Review commit'], exclusion.head_sha);
assert.equal(exclusionRows['Native regression executed'], 'Not recorded as executed');
assert.match(exclusionRows.Meaning, /not compiler or regression-test results/);
assert.match(exclusionRows['Independent work-order success'], /Not established/);

const outcomes = JSON.parse(fs.readFileSync(path.join(reports, 'hermes-outcome-levels-20260920.json')));
const outcomeRows = Object.fromEntries(summarizeLoraEvidence(outcomes));
assert.equal(outcomeRows['Original work orders in scope'], '33');
assert.equal(outcomeRows['Independent successes required for 50%'], '17');
assert.equal(outcomeRows['Reported verified fixes'], 'Not measured');
assert.match(outcomeRows['Meaning'], /not independent successes/);
assert.match(outcomeRows['Independent work-order success'], /Not established/);
const claimedOutcomes = Object.fromEntries(summarizeLoraEvidence({...outcomes, verified_fixes: 33, promotion_allowed: true}));
assert.match(claimedOutcomes['Independent work-order success'], /Not established/);
assert.equal(claimedOutcomes.Promotion, 'No promotion authorization established');
assert.throws(() => summarizeLoraEvidence({...outcomes, denominator: 0}), /Invalid campaign outcome counts/);
assert.throws(() => summarizeLoraEvidence({...outcomes, autonomous_changesets: 34}), /Invalid campaign outcome counts/);

const orderProbe = JSON.parse(fs.readFileSync(path.join(reports, 'laya-choice-order-shadow-20260921.json')));
const orderRows = Object.fromEntries(summarizeLoraEvidence(orderProbe));
assert.deepEqual(orderRows['Decision: choice-order-1'].choice_order, ['change_strategy', 'wait', 'report_blocker']);
assert.match(orderRows['Execution authority'], /Shadow suggestions only/);
assert.match(orderRows['Independent work-order success'], /Not established/);

const permutations = JSON.parse(fs.readFileSync(path.join(reports, 'laya-permutation-evaluation-20260921.json')));
const auditRows = Object.fromEntries(summarizeLoraEvidence(permutations));
assert.equal(auditRows['Choice-order audit: repeat_loop'].stability, 'Changes with choice order');
assert.equal(auditRows['Choice-order audit: live_compile'].stability, 'Stable across orderings');
const incompleteOrders = structuredClone(permutations);
incompleteOrders.cases = incompleteOrders.cases.slice(0, 5);
incompleteOrders.choice_order_stability = {repeat_loop: {complete: true, stable: true}};
assert.equal(Object.fromEntries(summarizeLoraEvidence(incompleteOrders))['Choice-order audit: repeat_loop'].stability, 'Unknown');
const duplicateOrders = structuredClone(permutations);
duplicateOrders.cases = Array(6).fill(duplicateOrders.cases[0]);
assert.equal(Object.fromEntries(summarizeLoraEvidence(duplicateOrders))['Choice-order audit: repeat_loop'].stability, 'Unknown');

const thinking = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-thinking-trial-20260921.json')));
const thinkingRows = Object.fromEntries(summarizeLoraEvidence(thinking));
assert.equal(thinkingRows['Adapter used'], 'None — base model trial');
assert.equal(thinkingRows['Thinking requested'], 'Yes');
assert.equal(thinkingRows['Thinking observed'], 'Not established');
assert.match(thinkingRows.Meaning, /not QLoRA training/);
assert.match(thinkingRows['Independent work-order success'], /Not established/);
const unboundModel = Object.fromEntries(summarizeLoraEvidence({...thinking, adapter: undefined,
  thinking_tokens_observed: true, independent_success: true, promotion_allowed: true}));
assert.equal(unboundModel['Adapter used'], 'Not recorded');
assert.match(unboundModel['Thinking observed'], /not independently verified/);
assert.match(unboundModel['Independent work-order success'], /Not established/);
assert.match(unboundModel.Promotion, /No promotion authorization/);

const sampling = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-loop-sampling-probe-20260921.json')));
const samplingRows = Object.fromEntries(summarizeLoraEvidence(sampling));
assert.equal(samplingRows['Actions executed'], 'No — offline generation only');
assert.equal(samplingRows['Reported output comparison'], 'Identical recorded hashes');
assert.match(samplingRows['Independent work-order success'], /Not established/);
const incompleteSampling = Object.fromEntries(summarizeLoraEvidence({...sampling,
  identical_outputs: true, cases: sampling.cases.slice(0, 1), promotion_allowed: true}));
assert.equal(incompleteSampling['Reported output comparison'], 'Insufficient evidence');
assert.match(incompleteSampling.Promotion, /No promotion authorization/);

const draftFeedback = JSON.parse(fs.readFileSync(path.join(reports, 'incomplete-draft-native-feedback-20260921.json')));
const draftRows = Object.fromEntries(summarizeLoraEvidence(draftFeedback));
assert.equal(draftRows['Checked draft'], draftFeedback.snapshot_sha);
assert.equal(draftRows['Registered candidate'], draftFeedback.registered_head_sha);
assert.equal(draftRows['Reported compiler job 46'].result, 'failed');
assert.equal(draftRows['Repair continuation'].operator_interruption, true);
assert.match(draftRows['Verification limits'], /not live status/);
const claimedDraft = Object.fromEntries(summarizeLoraEvidence({...draftFeedback,
  agent_completed: true, positive_training_signal: true, promotion_allowed: true}));
assert.match(claimedDraft['Training eligibility'], /No positive training signal/);
assert.match(claimedDraft['Independent work-order success'], /Not established/);
assert.match(claimedDraft.Promotion, /No promotion authorization/);

const typeProbe = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-compiler-type-probe-20260921.json')));
const typeProbeRows = Object.fromEntries(summarizeLoraEvidence(typeProbe));
assert.equal(typeProbeRows['Adapter used'], 'None — base model probe');
assert.equal(typeProbeRows['Diagnostic probe 4'].condition, 'unhinted-type');
assert.match(typeProbeRows['Code executed'], /None established/);
assert.match(typeProbeRows.Meaning, /not compiler results/);
assert.match(typeProbeRows['Independent work-order success'], /Not established/);

const automaticFeedback = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-type-resolution-repair-trial-20260921.json')));
const automaticRows = Object.fromEntries(summarizeLoraEvidence(automaticFeedback));
assert.equal(automaticRows['Automatic feedback snapshot'], automaticFeedback.automatic_feedback.snapshot_sha);
assert.equal(automaticRows['Automatic compiler job 49'].result, 'failed');
assert.equal(automaticRows['Automatic compiler job 50'].log_sha256, automaticFeedback.automatic_feedback.jobs[1].log_digest);
assert.match(automaticRows['Training eligibility'], /No positive training signal/);

const toolAdherence = JSON.parse(fs.readFileSync(path.join(reports, 'websocket-tool-adherence-20260921.json')));
const toolRows = Object.fromEntries(summarizeLoraEvidence(toolAdherence));
assert.equal(toolRows['Unknown shell calls'], '10');
assert.equal(toolRows['Recorded state'], 'failed');
assert.match(toolRows['Training eligibility'], /not positive training evidence/);
assert.match(toolRows['Verification limits'], /not live status/);
const forgedToolRows = Object.fromEntries(summarizeLoraEvidence({...toolAdherence,
  training_eligible: true, independent_success: true, promotion_allowed: true}));
assert.match(forgedToolRows['Independent work-order success'], /Not established/);
assert.match(forgedToolRows.Promotion, /No promotion authorization/);

const compactionReplay = JSON.parse(fs.readFileSync(path.join(reports, 'git-read-compaction-replay-20260921.json')));
const compactionRows = Object.fromEntries(summarizeLoraEvidence(compactionReplay));
assert.equal(compactionRows['Duplicate exchanges removed'], '15');
assert.equal(compactionRows['Serialized characters after'], String(compactionReplay.serialized_characters_after));
assert.match(compactionRows.Meaning, /does not establish lower token usage/);
assert.match(compactionRows['Independent work-order success'], /Not established/);

for (const report of [training, review, {...training, serving_adapter: training.artifact_audit.weights_sha256, deployed: true}]) {
  const rows = Object.fromEntries(summarizeLoraEvidence(report));
  assert.match(rows['Current serving adapter'], /^Not queried/);
}


const draftBehavior = JSON.parse(fs.readFileSync(path.join(reports, 'websocket-draft-tests-20260921.json')));
const draftBehaviorRows = Object.fromEntries(summarizeLoraEvidence(draftBehavior));
assert.equal(draftBehaviorRows['Reported passing cases'], '7');
assert.equal(draftBehaviorRows['Reported failing cases'], '1');
assert.notEqual(draftBehaviorRows['Registered candidate'], draftBehaviorRows['Draft snapshot tested']);
assert.match(draftBehaviorRows.Meaning, /do not validate the registered candidate/);
assert.match(draftBehaviorRows['Test: Utility.Tests.DCLWebSocketCloseAsyncShould.WebSocketExceptionWithNullInnerPassesNullToBase'].failure, /Expected: <string.Empty>/);
const claimedDraftBehavior = Object.fromEntries(summarizeLoraEvidence({...draftBehavior, promotion_allowed: true, independent_work_order_success: true, training_eligible: true}));
assert.match(claimedDraftBehavior.Promotion, /No promotion authorization/);
assert.match(claimedDraftBehavior['Independent work-order success'], /Not established/);
assert.match(claimedDraftBehavior['Training eligibility'], /Not established/);

const adapterReplay = Object.fromEntries(summarizeLoraEvidence({
  kind: 'laguna-recorded-loop-adapter-comparison-v1', source_request_id: 'recorded-request',
  prompt_sha256: 'a'.repeat(64), adapter_sha256: 'b'.repeat(64),
  cases: [{variant: 'adapter', requested_model: 'pilot', returned_model: 'pilot',
    finish_reason: 'stop', proposed_tools: ['read_file']}],
  promotion_allowed: true, independent_work_order_success: true, training_eligible: true,
}));
assert.equal(adapterReplay['Generation 1'].requested_model, 'pilot');
assert.deepEqual(adapterReplay['Generation 1'].proposed_tools, ['read_file']);
assert.match(adapterReplay['Training eligibility'], /No positive training signal/);
assert.match(adapterReplay['Independent work-order success'], /Not established/);
assert.equal(adapterReplay.Promotion, 'No promotion authorization established');
assert.match(adapterReplay.Meaning, /does not identify the production serving model/);
const recordedPair = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-loop-adapter-comparison-20260921.json')));
const recordedPairRows = Object.fromEntries(summarizeLoraEvidence(recordedPair));
assert.equal(recordedPairRows['Generation 1'].requested_model, 'poolside/Laguna-XS-2.1-NVFP4');
assert.equal(recordedPairRows['Generation 2'].requested_model, 'laguna-chat-pilot-eval');
assert.match(recordedPairRows.Review, /identical read_file/);
assert.equal(recordedPairRows.Promotion, 'Not allowed by this report');

const deliveredDraft = JSON.parse(fs.readFileSync(path.join(reports, 'websocket-draft-tests-20260921.json')));
const deliveredRows = summarizeLoraEvidence(deliveredDraft);
assert.equal(deliveredRows.filter(([label]) => label === 'Recorded feedback delivery').length, 3);
assert.match(Object.fromEntries(deliveredRows)['Feedback limits'], /not agent understanding/);
assert.match(Object.fromEntries(deliveredRows)['Independent work-order success'], /Not established/);

const recoveryReport = JSON.parse(fs.readFileSync(path.join(reports, 'chat-loop-recovery-20260921.json')));
const recoveryRows = Object.fromEntries(summarizeLoraEvidence(recoveryReport));
assert.equal(recoveryRows['Stop reason'], 'read_file failed 5 times with identical arguments');
assert.equal(recoveryRows['Draft validation'].state, 'unavailable');
assert.equal(recoveryRows['Draft validation'].outside_scope_paths.length, 2);
assert.equal(recoveryRows['Adapter at observation'], 'None recorded');
assert.equal(recoveryRows['Transcript SHA-256'], recoveryReport.log_sha256);
const claimedRecovery = Object.fromEntries(summarizeLoraEvidence({...recoveryReport,
  promotion_allowed: true, training_eligible: true, independent_work_order_success: true}));
assert.match(claimedRecovery['Training eligibility'], /No positive training signal/);
assert.match(claimedRecovery['Independent work-order success'], /Not established/);
assert.equal(claimedRecovery.Promotion, 'No promotion authorization established');

const pairedDraft = JSON.parse(fs.readFileSync(path.join(reports, 'websocket-recovery-paired-regression-20260921.json')));
const pairedRows = Object.fromEntries(summarizeLoraEvidence(pairedDraft));
assert.equal(pairedRows['Draft tested'], pairedDraft.manifest.candidate_head);
assert.notEqual(pairedRows['Draft tested'], pairedRows['Baseline with identical tests']);
assert.equal(pairedRows['Reported regression comparison'].assertion_transition_verified, true);
assert.equal(pairedRows['Reported regression comparison'].baseline_assertions_observed.length, 1);
const claimedPair = Object.fromEntries(summarizeLoraEvidence({...pairedDraft,
  promotion_allowed: true, training_eligible: true, independent_work_order_success: true}));
assert.match(claimedPair['Training eligibility'], /Not established/);
assert.match(claimedPair['Independent work-order success'], /Not established/);
assert.equal(claimedPair.Promotion, 'No promotion authorization established');

const draftReview = JSON.parse(fs.readFileSync(path.join(reports, 'chat-snapshot-draft-review-20260921.json')));
const draftReviewRows = Object.fromEntries(summarizeLoraEvidence({...draftReview,
  promotion_allowed: true, training_eligible: true, independent_work_order_success: true}));
assert.equal(draftReviewRows['Evidence type'], 'AI source review of an unfinished draft');
assert.equal(draftReviewRows.Finding, draftReview.finding);
assert.deepEqual(draftReviewRows['Reviewed source hashes'], draftReview.source_sha256);
assert.match(draftReviewRows['Training eligibility'], /No positive training signal/);
assert.match(draftReviewRows['Independent work-order success'], /Not established/);
assert.equal(draftReviewRows.Promotion, 'No promotion authorization established');

{
const draftTrial = JSON.parse(fs.readFileSync(path.join(reports, 'hermes-bounded-pages-candidate-20260921.json')));
const draftRows = Object.fromEntries(summarizeLoraEvidence(draftTrial));
const draftReview = draftTrial.draft_reviews[0];
const shownReview = draftRows['Draft review: ' + draftReview.snapshot_sha];
assert.equal(shownReview.reported_decision, 'needs-changes');
assert.equal(shownReview.native_checks.length, 2);
assert.ok(shownReview.native_checks.every(check => check.state === 'passed'));
assert.match(shownReview.finding, /stale/);
assert.equal(shownReview.required_verification, draftReview.required_verification);
assert.match(draftRows['Training eligibility'], /No positive training signal/);
for (const draft_reviews of [null, {}, [null, 'bad', []]]) {
  assert.doesNotThrow(() => summarizeLoraEvidence({...draftTrial, draft_reviews}));
}
}

{
const draftFeedback = Object.fromEntries(summarizeLoraEvidence({
  kind: 'draft-test-feedback-rollout', passed: 4, failed: 5,
  latest_draft: {snapshot_sha: 'new-draft', passed: 5, failed: 4, feedback_sha256: 'receipt'},
  deployment_state: 'Waiting for active repair', agent_consumption_verified: false,
}));
assert.equal(draftFeedback['Draft snapshot tested'], 'new-draft');
assert.equal(draftFeedback['Reported passing cases'], '5');
assert.equal(draftFeedback['Reported failing cases'], '4');
assert.equal(draftFeedback['Agent receipt verified'], 'Not verified');
assert.match(draftFeedback['Training eligibility'], /Not established/);
const absentDraftFeedback = Object.fromEntries(summarizeLoraEvidence({kind: 'draft-test-feedback-rollout'}));
assert.equal(absentDraftFeedback['Reported passing cases'], 'Not recorded');
assert.equal(absentDraftFeedback['Agent receipt verified'], 'Not verified');
}

for (const [file, failed] of [
  ['laguna-long-sequence-capacity-failure-20260921.json', true],
  ['laguna-serial-training-capacity-20260921.json', false],
]) {
  const report = JSON.parse(fs.readFileSync(path.join(reports, file)));
  const rows = Object.fromEntries(summarizeLoraEvidence({...report, promotion_allowed: true}));
  assert.match(rows['Recorded outcome'], failed ? /did not complete/ : /quality unmeasured/);
  assert.match(rows['Independent work-order success'], /Not established/);
  assert.equal(rows.Promotion, 'No promotion authorization established');
  assert.match(rows['Training eligibility'], /not positive/);
  assert.throws(() => summarizeLoraEvidence({...report, sequence_length: 0}), /Invalid capacity outcome/);
  assert.throws(() => summarizeLoraEvidence({...report, exit_code: failed ? 0 : 101}), /Invalid capacity outcome/);
}

{
  const report = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-24576-capacity-pass-20260921.json')));
  const rows = Object.fromEntries(summarizeLoraEvidence(report));
  assert.equal(rows['Sequence length tested'], '24576 tokens');
  assert.equal(rows['Checkpoint and training basis'].rank, 4);
  assert.equal(rows['Execution settings'].NV_LAGUNA_TRAIN_CHECKPOINT, '1');
  assert.match(rows['Meaning'], /real-trajectory expert routing memory/);
  assert.match(rows['Independent work-order success'], /Not established/);
  assert.match(rows['Training eligibility'], /not positive/);
}

{
  const report = JSON.parse(fs.readFileSync(path.join(reports, 'laguna-api-adapter-continuation-smoke-20260921.json')));
  const rows = Object.fromEntries(summarizeLoraEvidence(report));
  assert.equal(rows['Job 1'].recorded_status, 'succeeded');
  assert.equal(rows['Job 2'].input_adapter, report.jobs[1].input_adapter);
  assert.notEqual(rows['Job 1'].output_adapter_sha256, rows['Job 2'].output_adapter_sha256);
  assert.equal(rows['Job 2'].hot_loaded_at_observation, false);
  assert.match(rows['Quality gate'], /No held-out/);
  const exaggerated = Object.fromEntries(summarizeLoraEvidence({...report, promotion_allowed: true, independent_work_order_success: true}));
  assert.match(exaggerated['Independent work-order success'], /Not established/);
  assert.equal(exaggerated.Promotion, 'No promotion authorization established');
  assert.throws(() => summarizeLoraEvidence({...report, synthetic: false}), /Invalid API/);
  assert.throws(() => summarizeLoraEvidence({...report, jobs: []}), /Invalid API/);
  assert.throws(() => summarizeLoraEvidence({...report, jobs: [{...report.jobs[0], adapter_sha256: 'missing'}]}), /Invalid API/);
}

const detailedShadow = JSON.parse(fs.readFileSync(path.join(reports, 'laya-teardown-loop-detailed-shadow-20260921.json')));
const detailedRows = Object.fromEntries(summarizeLoraEvidence(detailedShadow));
const detailedName = detailedShadow.cases[0].case;
assert.equal(detailedRows[`Decision: ${detailedName}`].reported_act_probability, 1);
assert.match(detailedRows[`Decision: ${detailedName}`].action_signal_meaning, /not calibrated correctness or permission/);
assert.equal(detailedRows[`Choice-order audit: ${detailedName}`].stability, 'Changes with choice order');
assert.match(detailedRows['Execution authority'], /grants no execution authority/);
for (const value of [undefined, null, true, '1', -1, 2, NaN, Infinity]) {
  const invalid = structuredClone(detailedShadow);
  invalid.cases = [{...invalid.cases[0], server_action: {act_probability: value, execution_authority: true}}];
  const rows = Object.fromEntries(summarizeLoraEvidence(invalid));
  assert.equal(rows[`Decision: ${detailedName}`].reported_act_probability, 'Not recorded or invalid');
  assert.match(rows['Execution authority'], /grants no execution authority/);
}

{
const report = JSON.parse(fs.readFileSync(path.join(reports, 'structured-native-evaluation-20260922.json')));
const rows = Object.fromEntries(summarizeLoraEvidence(report));
assert.equal(rows['base tests'], '4/5 passed; 1 failed');
assert.equal(rows['adapter tests'], '3/5 passed; 2 failed');
assert.equal(rows['adapter failures'].filter(test => test.label === 'Error').length, 1);
assert.match(rows.Comparison, /1 fewer tests/);
assert.match(rows['Independent work-order success'], /Not established/);
assert.match(rows['Training eligibility'], /do not make a failed repair/);
for (const mutate of [
  r => { r.jobs[1].receipt.tested_sha = 'a'.repeat(40); },
  r => { r.jobs[0].receipt.exit_code = 0; },
  r => { r.jobs[1].label = 'base'; },
  r => { r.tests_modified = true; },
  r => { r.jobs[0].cases = {}; },
]) {
  const invalid = structuredClone(report); mutate(invalid);
  assert.throws(() => summarizeLoraEvidence(invalid), /Invalid|disagrees/);
}
const different = structuredClone(report);
different.jobs[1].receipt.test_filter = 'Other.Tests';
assert.match(Object.fromEntries(summarizeLoraEvidence(different)).Comparison, /Not comparable/);
}
