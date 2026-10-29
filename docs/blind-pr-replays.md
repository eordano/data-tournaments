# Blind historical bug replays

Historical fixes supply tasks and withheld verification evidence. They are not synthetic agent trajectories or proof that an agent solved the issue.

1. Screen the latest 200 public Unity Explorer PRs. Require a merged, explicit fix; keep bundled fixes separate. Reserve PRs overlapping the original campaign reports or merged during/after its issue window. Retain the complete screening inventory and source hashes.
2. Review the original issue text for solution leakage. Give Hermes only that problem report and a checkout at the PR's merge base. The guest gets a single-commit Git snapshot; the reference head must be absent. Forward only the local model relay, with no Forge or client API access. Each attempt has a fresh home, 180 turns and a two-hour budget.
3. Preserve the actual prompt, terminal trajectory, candidate patch, exit status and hashes. An empty patch, timeout or plausible explanation is not a successful repair. Operator manifests and reference patches stay outside the guest workspace.
4. After authoring, compare behavior using the historical regression tests, kept unchanged and hidden during authoring. Require a meaningful baseline failure, a passing historical-reference control and passing candidate tests under the same editor and dependencies. An import, dependency or compiler failure is not a reproduced defect. Review candidate scope and test changes separately; byte-for-byte agreement with the historical patch is not required.
5. Admit only real, verified agent exchanges to SFT. Preserve their response IDs, original prompts/tool results, source hashes and verification receipts. Do not invent reasoning or substitute the historical patch for agent output. Keep independent issue origins separate across training and validation, and preserve existing holdouts when continuing an adapter.

`bin/pr_replay_corpus.py` writes the screening inventory. `python -m bin.pr_replay_run` runs one operator-reviewed case in the isolated Hermes microVM. Run it from this project with an explicit service PATH (including Git, Nix and runuser); it needs access to the local mirror and worker account. Its output remains `training_eligible: false`: verification and dataset admission are separate steps, never inferred from process success.

Raw corpus files and replay workspaces live under this project's ignored `.data/` directory. Do not commit raw model transcripts or credentials. Summary reports belong in the operator's `reports/` directory, which is not published with this project.

The first corpus screened 200 PRs: 25 standalone candidates, 4 bundled cases, 22 excluded for evaluation overlap, 61 merged PRs without explicit fix classification, and 88 unmerged PRs. These are screening counts, not confirmed defects or successful trajectories. Historical issue bodies can be incomplete and historical code may need older installed Unity editors or cached LFS assets. Each case must pass those readiness checks.

`bin/pr_replay_capture.py --run RUN --server-records TRAJECTORIES.jsonl` captures the completed attempt's exact server records, matched to Hermes API response log entries. It reports missing records and keeps failed attempts ineligible. These files contain full prompts and code and should remain private artifacts.

`bin.pr_replay_compare.compare_replay` compares all three NUnit runs against exact expected commit IDs, editor, worker, filter and XML hashes. Even a successful comparison still needs a fixture-tree audit and candidate/trajectory review before admission. The current runner never starts training or promotes an adapter automatically.

The optional `--toolsets terminal,todo` setting supports a recorded harness experiment without file tools; the default remains `terminal,file,todo`. Both operate inside the same isolated guest. Loop detection terminates repeated identical reads without increasing the allowed turn or time budgets.

`bin.pr_replay_fixture.reference_controls` constructs the baseline and reference trees and verifies that fixture creation changes only the specified historical test files and, optionally, local package locations. Exact package revisions and archive/file hashes must be recorded separately. Native workers may receive those pre-provisioned dependencies; agent guests do not. A fixture with missing dependencies remains blocked, even if its process exits nonzero.

A subsequent iteration can receive `--verification-feedback FEEDBACK.json`. This is recorded separately as `native-feedback`, not as blind discovery. The runner reconstructs the baseline fixture tree, checks it against the native receipt's commit, verifies the NUnit XML hash and derives the prompt feedback from actual failed assertions. Only failure names/messages and the passed count enter the agent prompt; historical implementation code is never supplied. The source checkout remains at the pre-fix revision. Test-feedback success must not be relabeled as an unaided campaign success.

Run replays sequentially under the shared worker account: Hermes enforces one microVM instance per account. A rejected concurrent launch is a harness failure, not an agent attempt. Preserve the native worker's Library/package cache before historical editor checks; Unity can remove unused cached package versions. Returning the worker to the pool requires restoring its original checkout and passing the current editor's compiler gate, not merely a clean Git status.

## Verified public reference fixes

The corpus may also include independently verified public Decentraland fixes.
These are historical code-edit SFT examples, not reconstructed agent trajectories
and not successful campaign executions. `bin.export_public_reference` replays the
fixture/source audit, binds both native receipts to the actual executed trees and
XML hashes, and requires the specified failures to become passing tests. A reviewed
spec selects only production paths covered by those tests. Public visibility,
issue overlap, and the relationship between those paths and tests require curation;
the exporter does not infer those facts from a passing test suite.

The initial curated spec is the operator run report (not published). GitHub's
unauthenticated repository API confirmed the upstream is public on 2026-09-21.
Its related reports precede the campaign evaluation window. The world-audio edit
in the same PR is excluded because the available tests cover SDK audio seeks.

Pass its exported directory through `compile_signal_dataset --public-reference`.
The compiler verifies artifact digests, keeps reference provenance on every row,
and splits whole defect origins. Keep related issues and follow-up PRs in the same
origin; use `--previous-dataset` for subsequent training to retain the holdout.
Do not use a new origin ID for another repair of an already included defect.

The 2026-09-21 pilot has six examples from three independent defects: four train,
two validation. This is the first valid split for this regression-only corpus.
Artifacts are under `/var/lib/data-tournaments-training/public-reference-pilot-20260921`:
`dataset`, checkpoint-chat-template `formatted`, and API-ready `prepared`.
Training has not been submitted by this export. Promotion remains disabled;
this tiny holdout cannot establish generalization or an improved agent success rate.

The prepared pilot subsequently trained successfully on the training host through the isolated
fine-tuning API: `ftjob-4b077c658c244d4895cbb063bac4c470`, 12 steps in 151 seconds.
See the operator run report (not published) for metrics and artifact hashes.
The 8,919,488-byte adapter is retained on the training host at
`$REPO_ROOT/.data/laguna-public-reference-pilot-20260921/adapter`.
Validation loss decreased from 3.672684 to 3.582400; both held-out examples improved.
All gradients were finite. The adapter was registered only in the isolated trainer,
never hot-loaded into serving, and that temporary API was stopped after completion.

## Pre-fix file context experiment

The first adapter's held-out generations missed the required lifecycle guard;
short excerpt prompts omitted surrounding APIs and state transitions. Both
`compile_signal_dataset` and `export_public_reference` now accept
`--full-file-context`. This reads the file from the exact pre-fix Git commit,
requires the target excerpt to occur exactly once, and keeps the revised excerpt
as the completion. Neither the current worktree nor reference file supplies
prompt context. Oversized examples are never truncated.

The contextual corpus at
`/var/lib/data-tournaments-training/context-reference-pilot-20260922/`
contains four training and two validation examples with the previous defect split
preserved using `--previous-dataset`. After checkpoint chat formatting, complete
training examples contain 1,435 / 4,194 / 1,705 / 1,747 tokens; validation examples
contain 1,429 / 1,352 tokens. Context changes do not establish improved repair
performance; this corpus still needs a controlled training/evaluation experiment.

## Structured edit experiment

Both exporters accept `--structured-edits` to include pinned pre-fix source and
emit a JSON edit (`path`, `source_sha256`, `old_text`, `new_text`).
`bin.structured_repair.validate_edit` applies a proposal in memory only after
checking exact source, allowed path, unique supplied excerpt, and a nonempty
change. `feedback` returns deterministic rejection reasons for another agent
attempt. It never labels a syntactically valid edit a verified fix: compilation
and regression tests remain required, and arbitrary extra code in a replacement
is not semantically validated by the edit parser.

The first structured corpus is at
`/var/lib/data-tournaments-training/structured-reference-pilot-20260922/dataset`.
It preserves the original four training / two validation examples and held-out
defect. It has not yet been trained or evaluated. This is an experimental export
and validation interface; the production Hermes runner is unchanged.

`python -m bin.evaluate_structured_repairs --dataset DATASET/validation.jsonl
--output NEW_RESULTS.jsonl --port 18449 --models BASE_ID ADAPTER_ID` runs the
structured comparison against an isolated loopback server. It checks the raw
validation file against its manifest, alternates model order, and allows two
attempts per prompt. Only deterministic edit-validator errors are supplied on
retry; reference completions are never included in requests. Returned model IDs
must match, and truncated responses are rejected even if their text parses.
The output retains requests, responses, and validation verdicts. `edit_valid`
means only that the source-bound replacement can be formed in memory, not that
it compiles, fixes the defect, or qualifies for promotion.

Native verification of the structured pilot found the base candidate passed
4/5 tests and the adapter candidate passed 3/5. Both failed the rapid-close race;
the adapter also duplicated module callbacks. A subsequent adapter request with
the two actual failures reproduced exactly the same candidate hash, so it was
not dispatched for another identical native check. Both native jobs are terminal.

`feedback_from_native(..., include_test_errors=True)` can include NUnit `Error`
results for repair feedback (mock assertion failures can have this label).
The default stricter assertion filter is unchanged. This option does not admit
examples for training. `structured_repair.feedback` accepts
`failed_candidate_sha256` to reject a repeated failed proposal. Callers must scope
those hashes to the same task, source, test fixture and verification environment;
this helper does not maintain a global failure cache or change the live runner.

The evaluation library's `evaluate(..., verify=callback)` now supports a bounded
code-check loop. The callback receives the complete candidate text and must
return `passed`, `failed`, or `blocked`, its exact candidate SHA-256, and a recorded
evidence SHA-256. Failure feedback is passed to the next model attempt; failed
candidate hashes are remembered only within this invocation. A repeated failed
candidate does not invoke the verifier again. Infrastructure blockers stop the
loop. Even `checks_passed` remains distinct from reviewed work-order success.
The caller must actually validate the native receipt/XML; the evaluator checks
the callback contract, not the contents of an external evidence store.

A replay using the recorded initial and repeated adapter responses and the actual
native failure produced two attempts but only one verifier callback, ending in
`repeated_failed_candidate`. See the operator run report (not published).
This is a deterministic replay, not a new model inference or Unity test. The CLI
still runs edit-contract checks only unless a caller supplies the native adapter;
no production Hermes dispatch behavior was changed by this experiment.

Historical CI fixes use offline API fixtures separately from native Unity checks.
`bin/verify_ci_artifact_reference.py --controls CONTROLS.json --out NEW_DIRECTORY`
executes the unchanged artifact-selection shell fragment from the pinned PR #9957
base/reference files. The four fixtures cover a normal run, a repository page
missing the fast platform, repeated attempts with an expired artifact, and a
macOS-only run. Exact environment-file output is the assertion; successful shell
exit alone is insufficient. The stub permits only the two recorded read routes
and evaluates the original jq expressions. The controls file includes both full
source files and their digests and must come from the pinned Git objects.

the operator run report (not published) is reference-control
evidence, not an agent trajectory or a live GitHub workflow result. `bin.export_ci_reference` independently loads the pinned Git source, reruns all
controls, and requires the full file difference to equal the executed fragment
replacement before admission. Its source-bound JSON edit retains the pre-fix
file context. The loader checks the verification artifact digest and labels this
signal `historical_reference_offline_regression`, distinct from native Unity
regressions and generated agent trajectories. Preserve the previous held-out
origins when adding this reference to a dataset.

For a public fix without a usable original issue, `pr_replay_run --problem-spec`
accepts an explicit `operator-replay-problem-v1` document with title, problem, and
literal relative write scope. It records `operator-problem` provenance, never
claims an original bug report, and withholds the historical reference as in the
issue-based replay. Use behavioral symptoms and acceptance criteria rather than
solution code. Candidate capture retains every Git-visible change; any path outside the declared
scope produces `scope_violation` instead of `awaiting_verification`. Directory
scopes end in `/`; other scopes match exactly. Renames are checked as both source
and destination paths, so moving an out-of-scope file cannot hide its deletion. The
original issue mode retains its Unity source scope and rejects PR bodies.
