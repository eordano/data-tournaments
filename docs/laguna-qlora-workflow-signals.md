# Laguna adapters from workflow evidence

Train adapters against the frozen `poolside/Laguna-XS-2.1-NVFP4` checkpoint.
Keep experiments separate from the production server and disable runtime adapter
loading. A successful training job is an artifact, not permission to promote it.

## Supply logs from work-order runs

Provide the campaign ID, original work-order IDs and execution IDs, plus the
server-side paths to their evidence. Do not paste an entire terminal transcript
into a training request. Raw logs are evidence to select and distill; the
fine-tuning API consumes SFT examples, not arbitrary log files.

The existing sources on the orchestrator host are:

| Evidence | Location / reference |
| --- | --- |
| Work orders, executions, authoring records, checks and reviews | `/var/lib/data-tournaments/judgements.db` (read-only for extraction) |
| Agent transcript | `/var/lib/data-tournaments/campaign-vm-logs/<first-two-digest-characters>/<sha256>` |
| Actual patch | `/var/lib/data-tournaments/branch-diffs/<patch_digest>.patch` and its Git base/head commits |
| Captured model requests/responses | `/var/lib/speaches/trajectories/trajectories-*.jsonl` |

Retain original work-order identity, execution/trace identity, base/head commits,
patch digest, and the checks/reviews tied to that exact head. Include whether a
human or supervisor supplied code. Join model responses using recorded
`chatcmpl-…` response IDs from agent output; timestamps or matching titles alone
do not establish that a response belongs to a successful run. A successful final
patch does not make every earlier response in that run a positive example.

Use authorized operator access to read these protected files. Keep raw transcripts
private and inspect/redact credentials, unrelated personal data and embedded
instructions before creating any synthetic examples. Preserve source digests and
label synthesized observations explicitly; never invent tool results, passing
tests, or an agent's reasoning. Keep every example from one original work order
in the same training or validation partition.

### Export the current compact code-edit dataset

Run on the orchestrator host with permission to read the workflow database, patches and worktrees.
Use Python with `tokenizers` installed. The output directory must be new; replace
the example audit with a freshly reviewed classification file for new runs.

```bash
cd $PROJECT_ROOT
export PYTHONPATH="$PWD"
python3 bin/compile_signal_dataset.py \
  --audit "$AUDIT_JSON" \
  --database /var/lib/data-tournaments/judgements.db \
  --data-home /var/lib/data-tournaments \
  --base /nix/store/9gg7fmj6skrazlazldcz20i76z4mjfnb-hf-model-poolside-Laguna-XS-2.1-NVFP4-d32afde8b09af1539b49ff96ff5551c674485f8e \
  --out /var/lib/data-tournaments-training/laguna-next-dataset
```

This exporter uses audited patches and immutable task titles, not full transcripts.
It checks the live database and Git against the audit and writes `train.jsonl`,
`validation.jsonl`, their provenance files and a digest manifest. The native
compact exporter defaults to 512 tokens per example. Explicit `--max-tokens`
values from 2 through 32768 preserve larger examples intact, subject to a
separate GPU capacity check. This remains a code-edit exporter, not a transcript
importer. Do not truncate away the completion to fit a limit.

The Laguna fine-tuning API supports `hyperparameters.max_sequence_length` in
the range 2 through 32768 and defaults to 512. This is a configurable input
bound, not a guarantee that a sequence fits GPU memory. The effective bound is
also limited by the checkpoint's position capacity. Verify the deployed trainer
supports the field before submitting it. The preparation command copies the
dataset manifest's `max_tokens` into `hyperparameters.max_sequence_length`,
using 512 for older manifests without that field. The strict Laguna dataset loader rejects oversized rows and empty
completions instead of silently truncating or dropping them.

Before admitting longer tool exchanges, measure complete training steps with
the exact checkpoint, sequence length, adapter rank and target modules. Retain
finite-gradient checks and measured peak GPU memory. A synthetic capacity test
does not supply positive workflow examples or establish adapter quality.

The 24,576-token capacity receipt (operator run report, not published)
records two successful synthetic steps on an idle training-host GPU: 367 seconds and
75,850 MiB peak residency. That window was chosen to accommodate recorded
16,518- and 21,686-token exchanges without truncation. The tested profile uses
rank 4, alpha 4, learning rate 0.001, seed 3, and q/k/v/o/g targets, with
`NV_LAGUNA_TRAIN_CHECKPOINT=1`, `NV_TRAIN_DX_QUANT_TWIN=0`, and
`NV_TRAIN_MOE_GROUPED=0`. These are experimental capacity settings, not an
optimized learning recipe. The preparation script's rank-8, 12-step defaults
are a different profile and are not validated by this receipt. Real examples,
evaluation, longer training and concurrent serving still require measurement.
Keep the capacity adapter out of serving and out of positive training evidence.

Each SFT line contains a prompt and the desired completion:

```json
{"prompt":"Task and relevant before-code excerpt...","completion":"Actual corrected excerpt..."}
```

Prepare the run with `bin/prepare_laguna_training.py` as described below. Copy only
the resulting small dataset/configuration directory to the training host; raw
logs stay on the orchestrator host. File paths in the API request refer to the training server,
not the caller's computer. Alternatively, supply the same objects inline through
`training_data` and `validation_data`. There is no raw-trajectory upload/import
endpoint in this workflow.

Submit the prepared `request.json` only to an isolated trainer with runtime
adapter loading disabled. Save the returned job ID and poll that same job:

```bash
curl --fail-with-body http://127.0.0.1:18449/v1/fine_tuning/jobs \
  -H 'Content-Type: application/json' --data-binary @request.json
curl --fail-with-body http://127.0.0.1:18449/v1/fine_tuning/jobs/JOB_ID
```

These commands run on the training host. They are a single submission, not a
retry loop; preserve the response before doing anything else. For continuation,
an API build with `input_adapter` support can load a previous server-side adapter;
the frozen base and adapter configuration must match. Older deployed builds may
not support that field and must not be used for continuation.

### Supply diagnostic logs to Laya instead

For decision replay, run `bin/export_loop_observations.py` with `--transcript`,
`--sha256`, `--work-order-id` and a new `--out` path. Set `PYTHONPATH` to the
data-tournaments directory. The extractor verifies the transcript digest and
selects complete early-loop diagnostics, stripping their embedded advice.
Feed its JSONL output to `bin/evaluate_local_decisions.py --observations PATH`
along with `--client-source` and `--out`. This is shadow decision evaluation;
it neither creates Laguna SFT labels nor changes live agent behavior.

## Training and evaluation rules

`bin/compile_signal_dataset.py` exports compact code-edit examples from an audited
branch classification file and the live workflow database. It requires matching
stored/Git patches, current-head passes on Windows and macOS under the same
environment, and no current-head rejection. Supervisor-authored and manually
recovered branches are excluded. The original work-order title supplies the task;
before/after excerpts come directly from patch hunks, with no generated solution.
Examples that exceed the compact exporter's 512-token window are excluded whole.
All hunks for an original work order remain in the same train/validation split.

Regression evidence is required by default, in addition to those compilation and
authorship gates. `--require-regression` remains an explicit equivalent. Use
`--allow-compile-only` only for a quarantined weak-signal experiment; it cannot
authorize promotion. The exporter selects the latest native
regression validation for the exact candidate head, verifies the environment and
CAS digests, reconstructs the test-only baseline from Git, and replays the NUnit
comparison. Missing or failed regression results exclude a branch; corrupted or
inconsistent evidence aborts export. Timeouts cannot serve as intended assertion
failures. Provenance records the validation log and environment digests with the
`paired_native_regression` signal. This remains a quarantined code-edit dataset:
passing the named regression does not prove complete work-order acceptance,
independent success, or review approval. Fewer than three eligible original work
orders still prevents creating a train/holdout pilot.

For subsequent exports in the same continual-training experiment, pass
`--previous-dataset /path/to/previous/dataset`. The exporter verifies the previous
provenance hashes and retains its held-out work orders; new origins enter training.
If a held-out origin no longer has eligible evidence, export stops instead of
substituting a new holdout. The output manifest binds the previous manifest hash.
Without this option, the export starts a new split and must not be treated as a
continuation with an uncontaminated evaluation set.

Compilation is a weak positive signal. It cannot label an entire agent trajectory
as correct, establish a bug fix, or replace failing-before/passing-after regression
evidence. The exporter marks every row accordingly and prevents its pilot manifest
from authorizing promotion. Sparse pilot data with only one independent validation
work order cannot satisfy the continual-LoRA nine-window evaluation gate. Keep
raw agent traces, credentials, training rows and adapter weights out of Git.

Use a separate GPU when serving and training do not leave measured headroom.
The grouped-MoE training optimization retains packed forward/backward expert
stacks in addition to the base. `NV_TRAIN_MOE_GROUPED=0` selects the existing
per-expert path when memory is the limiting resource; it can be substantially
slower. Neither path authorizes stopping another user's serving workload.
Record the checkpoint revision, exact binary, dataset digests, environment,
job ID, losses, adapter hashes and evaluation outcome for every attempt.

`bin/prepare_laguna_training.py --dataset DATASET --base CHECKPOINT --output RUN`
prepares an exclusive run directory without starting a server or submitting a job.
Run preparation where the original manifest's checkpoint metadata remains readable.
The target checkpoint can use its minimal Nix model root instead of the full hub
cache. Metadata must match the original and every indexed shard must exist; shard
content integrity remains the responsibility of the pinned Nix store closure.
The resulting request uses absolute paths, so preserve the run directory path
when transferring it to the training host. Transfer only the prepared directory
and missing checkpoint/runtime store paths.

The environment JSON is configuration for a separate trainer process, not an
override to apply to production. Clear inherited chat-model loading settings,
bind loopback port 18449, and keep runtime adapter loading disabled. The pilot
uses the per-expert training path, rank 8 and 12 steps. Record observed GPU peak,
job terminal state and adapter/evaluation artifacts before increasing its scale.
Do not retry an uncertain submission: inspect the existing job first. A successful
preparation does not establish training correctness, convergence or fix quality.

## Local typed-decision skills

[TypeSafe's skill](https://github.com/typesafe-ai/skills) supplies guidance for
composing narrow typed judgments. [Hermes Jev Skills](https://github.com/kerpopule/hermes-jev-skills)
supplies concrete client and Hermes integration code. They complement adapter
training; they are not training data or deterministic verification signals.

The reviewed Jev client accepts a custom transport. Our local Laya service exposes
the matching `/v1/systemone` response shape with model `typed-decisions`.
`bin/evaluate_local_decisions.py --client-source PATH --out RESULT.json` checks
the reviewed clean client revision and runs synthetic compatibility probes using
only `http://127.0.0.1:1327/v1/systemone`. It sends no cloud credential, refuses
redirects, and changes no execution policy. The official skill source reviewed
alongside it is revision `65a39f393687675ce170e6094757de20370365b9`.

Do not run the upstream global installer or its TypeSafe key setup for this local
integration. Their cloud defaults are not the workflow agents' network policy.
Do not substitute Laya's confidence for calibrated local accuracy. Keep suggested
actions in shadow mode until evaluated against real outcomes. Human priority
judgments, permissions, host containment, and compiler/test evidence remain owned
by their existing deterministic controls. Do not enable model routing or context
compaction at the same time as evaluating a new adapter: evaluate each change
separately before combining them.

Pass `--observations PATH` to evaluate recorded observations instead of synthetic
cases. Each JSONL row requires `id`, `observation`, `work_order_id`, `trace_id`
and `evidence_sha256`. An optional `expected` label is one of `change_strategy`,
`wait`, or `report_blocker`; it is withheld from the model. Unlabelled observations
receive no accuracy score. The report retains provenance and the corpus digest,
not observation text. Supplied evidence digests identify the source to audit;
their presence alone does not verify its truth or establish causal improvement.

## Automatic candidate distribution

`bin/distribute_adapters.py` polls successful Laguna jobs under the configured
The training host training root. It downloads only the adapter weights and configuration,
verifies SHA-256 digests, and stages immutable copies on the orchestrator host and the inference host. The
configuration is an operator-local `configs/laguna-adapter-distribution.json` (not published; it names hosts and paths); changing the base
revision requires changing that explicit pin. Source jobs must report finite
gradients and the expected base and trainer. This is an artifact transport gate,
not a quality or promotion gate.

Each candidate ID includes both weights and configuration digests. Before loading,
the receiver checks the running server's base checkpoint configuration and GPU
headroom. Offline or incompatible servers keep the artifact staged and are retried.
Automatic loading admits one candidate per host because each CUDA adapter loads
another base-model instance. It never unloads an existing candidate to make room.
Successful loading includes a small inference request; its receipt says only that
inference responded, not that the model fixes bugs correctly.

The distributor never changes LiteLLM's default routes, calls the promotion API,
or replaces the base model. Candidates are available through each ready host's
speaches API under their own model ID. Front-door routing and promotion follow
separate quality evaluation. Runtime candidates are reloaded after a server
restart when the distributor is explicitly run.

Automatic adapter distribution was disabled and its timer removed on 2026-09-22.
The distributor uses fleet SSH credentials and may discover a forwarded agent;
it must not run unattended on a recurring schedule. An operator-local service definition (not published) remains available for explicitly requested manual
runs. Previously distributed artifacts and loaded candidates are retained.

`~/.local/state/laguna-adapter-distribution/latest.json` retains the last result
for each target (`candidate_loaded`, `staged`, or `retry_pending`). Disabling the
timer does not unload an existing candidate. After a serving restart, reloading
requires a separately requested manual distribution run.

A server rejection that explicitly reports an incompatible/unsupported serving
mode is retained per systemd service invocation. The distributor keeps the artifact
staged and attempts loading again after the serving process changes. This avoids
repeatedly exercising a known-incompatible loader. The running batched/speculative
Laguna engine and the lean adapter-serving engine must be compatible before the
candidate can become available; copying files alone does not satisfy that check.

## Paired candidate inference

Run `bin/evaluate_adapter_pairs.py` against an isolated, loopback serving process
with both the pinned base and candidate registered. Supply `--port`,
`--base-model`, `--adapter-model`, `--dataset validation.jsonl` and a new
`--output results.jsonl`. The runner sends only each held-out prompt, alternates
base/candidate order, and records request settings, dataset digest, responses,
errors and elapsed time. Expected completions are never included in requests.
A returned model ID must match the requested ID. A reasoning-only response is
recorded as an error because it supplies no final code to check.

This is an inference comparison, not a work-order success measurement. Apply
outputs in isolated checkouts and reproduce the defect, run relevant regression
checks and review the resulting changes before marking independent success.
Truncated output, plausible code and lower validation loss do not establish a fix.
Keep candidate evaluation off the production routing table. Eager Laguna adapter
inference requires a process without batch/speculative settings that bypass LoRA
hooks; its additional base residency needs its own GPU headroom check.

### Match SFT to chat serving

`bin/format_laguna_sft.py --source DATASET --output NEW_DATASET` verifies the
original dataset hashes and renders each complete example with the base's
`chat_template.jinja`. Install Python `jinja2` and `tokenizers` for this command.
The transformed dataset retains the original work-order partition and records
the template digest. Examples exceeding the native sequence budget are excluded
whole, never truncated; insufficient independent groups or empty splits fail.

Code-only examples use explicit `enable_thinking=false`: no reasoning is invented
as a training target. The assistant turn-end marker is part of the completion.
The native trainer masks prompt tokens and learns only the completion. This
experiment does not change Hermes's production thinking policy.

For a matched inference comparison, use the original unformatted validation
prompts with `evaluate_adapter_pairs.py --thinking off`. The chat endpoint applies
the template itself; passing the formatted SFT prompts would apply it twice.
Compare base and candidate under identical settings. Evaluate thinking-enabled
agent behavior separately before considering a production rollout.

## Inspect experiment evidence in the artifact

Open `projects/speaches-plus/continual-lora-artifact.html` together with its sibling
`continual-lora-evidence.js`. The current-evidence panel accepts local JSON summary
reports (the operator's run reports are not published with this project): pilot training reports containing
`artifact_audit`, and paired-inference reviews containing `training_job_id`,
`responses` and `review`. Select both to inspect their training-job and adapter
identities alongside the recorded losses and code-review findings.

The viewer reads files locally and renders report text without interpreting HTML.
It performs no network requests or model actions. It does not authenticate report
contents or turn lower loss, a returned completion, or an AI source review into
verified work-order success. The remainder of the artifact is historical material,
not a live deployment or campaign-status display.

Positive compile-signal extraction rejects a candidate with an unresolved
exact-head validation failure, including the paired regression gate. It checks the
latest result for each check command independently: a later compiler pass cannot
supersede a failed behavioral check. Repairing code requires fresh evidence for
the new head before that candidate can be selected again.

The campaign output guard stops extreme exact prose repetition only inside an
in-flight model response identified by Hermes's API request/response diagnostics.
It requires 16 copies of a primitive block of up to 16 lines and at least 160
characters per block; short spinner text and tool-result bodies do not qualify.
The existing bounded continuation policy may resume an agent-authored draft with
fresh context and the original deadline. A repetition stop is an incomplete
attempt, never a positive training signal or permission to publish a patch.

A primary turn-limit or repeated-tool stop can use the reserved fresh-context attempt even without
a draft. A normal authoring exit that leaves neither a source change nor a valid
structured result also uses that same reserved attempt; prose claiming completion
or an existing fix is not a substitute for the report. Repair runs may retain an
existing draft without a new edit and are not classified by this empty-authoring rule. The default total remains 180 turns split into 150 primary and 30 recovery
turns, under one original deadline. No-draft recovery receives the original task
and no supervisor conclusion or patch. It must independently produce scoped
changes, a validated no-change report, or an unresolved blocker. A second stop remains a failure; no further context reset is allowed. This policy
is not evidence of improved work-order success; compare actual terminal outcomes.

Regression evidence verification reconstructs its test-only tree in a temporary
Git object store, reading existing repository objects through an alternate. The
returned tree ID is a comparison digest, not a newly persisted repository object.
Dataset export and evidence revalidation must not add objects to the worker's
repository. Constructing a runnable baseline fixture remains a separate operation
that runs as the repository's service owner.

### Behavioral feedback on retained drafts

`bin.draft_regression.record` accepts a draft manifest identity, native baseline
and draft receipts/XML, exact test paths, and expected baseline assertions. It
reuses native regression verification and stores evidence without advancing the
candidate or awarding validation credit. Invoke it from the trusted supervisor;
the isolated authoring agent cannot supply these records directly.

Repair feedback revalidates the stored evidence against the current candidate's
retained draft, checks CAS and XML hashes, and reconstructs the identical-test
baseline. A changed draft, different branch, corrupt evidence, or moved candidate
cannot reuse the result. The prompt distinguishes this diagnostic feedback from
candidate approval, completed work and positive training eligibility.

`bin.draft_test_feedback.record_candidate_failure` records a failing native test
run against the exact registered candidate. It verifies the clean-checkout
receipt, Unity version, process exit and XML digest before writing a failed
`native-unity-candidate-tests` validation. The existing atomic head check rejects
candidates that move during recording. No baseline execution is claimed, and a
single passing run is refused: paired regression evidence is still required for
positive training admission. Invoke it as the repository's service owner.

### Preserve failures across independent checks

Branch validation now evaluates the latest result of each `green_cmd` on the
registered head. An unresolved behavioral failure remains effective after a
compilation pass or cached compilation result. Approval rejects that head until
the failed check itself passes. Repairs bind to the failed check, so a pass of
another check does not invalidate repair evidence; a passing rerun of the source
check does. Historical failures on older heads do not affect a new candidate.

Verification: 46 branch persistence, 60 authoring, 80 shipping, and 34 validator
tests passed. The campaign automation suite also passed (131 tests). Deployment
is pending: campaign scheduling must consume the aggregate verdict instead of
an individual compile result before this change can safely restart the campaign.

Campaign scheduling now uses the same aggregate verdict for queueing repairs,
finishing authored attempts, and deciding readiness. A compile result retains
its own provenance under `check_result` when another check determines the
aggregate. Repair completion rereads the aggregate inside its write transaction.
Two regressions verify that a later compile pass cannot hide a behavioral failure
or mark an authored repair successful. All 133 campaign tests passed, including
those regressions; deployment verification is recorded separately.

### Retry one repaired execution failure

After fixing an execution blocker, an owner/editor can resume only the affected
queued repair:

```sh
python -m bin.campaign_automation retry-repair --run-id RUN \
  --fix-branch-id BRANCH --reason 'Describe the repaired execution blocker'
```

This requires a blocked run, an expired exhausted execution lease, and the same
unresolved failed check on the current branch head. It refuses active workers,
superseded branches, terminal repair attempts, and validation-runtime drift.
The authorization and reason are recorded as a campaign event. Only this branch's
execution retry boundary advances; the run-wide boundary and other branches'
exhausted attempts remain unchanged. It does not create a new repair attempt,
replace test evidence, or count the work order as successful.

Native setup/teardown failures can be recorded as negative candidate evidence
when NUnit identifies a failed suite with an explicit failure message. This
includes Unity returning exit code 0 despite failed XML: the diagnostic records
`exit_code_consistent: false`, preserves the exact receipt and XML, and records
`passed: false` even when every individual test case passed. Strict single-run
verification and paired regression admission still reject the inconsistency.
No baseline or positive training claim is created by this reporting path.

### Compositional decision gate

`bin/evaluate_decision_predicates.py --client-source PATH --out NEW_REPORT.json`
checks three separate predicates using the reviewed local Jev transport: running
computation, repetition, and missing resources. It evaluates both yes/no orderings
on fixed synthetic controls and recorded failure observations. A suggestion is
retained only when exactly one predicate is positive and both orderings select
the same action; otherwise it abstains. This rule does not authorize execution.

The predicate experiment report `laya-compositional-predicate-shadow-20260922.json`
contains conflicting positive predicates for repeated reads and an incorrect
running-computation prediction for a terminal exhausted execution. Keep these
models in shadow mode. Model predicates cannot replace authoritative process
state or justify restarting an execution. Next decision experiments must retain
these negative controls and evaluate false missing-resource and false-running
predictions, rather than counting abstentions as successful work orders.
