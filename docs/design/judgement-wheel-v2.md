# Judgement kinds, the semantic wheel, subjects, and pipeline specs (v2)

Status: CONTRACT for wave-12. Template-driven — no migration; old rubric
versions keep their exact stored semantics forever.

## 1. Two judgement kinds

PairJudgement: two artifacts (A left, B right), relational verdict.
SingleJudgement: one artifact, absolute verdict. Declared by the rubric
template, not the UI: `output_definition.judgement_kind: "pair" | "single"`
(absent ⇒ `"pair"`, every legacy template). A single judgement is NEVER
represented by duplicating one artifact into both pair slots.

## 2. The wheel: geometry signifies

PairJudgement renders a compass; position IS meaning. Horizontal axis = which
side the verdict is about (W/left = A, E/right = B); vertical = what happens to
that side (up: surface it ahead of the other; down: eject it from the pool).

| Position | Verdict | Meaning |
|---|---|---|
| N | `tie` | the order between them does not matter for scheduling |
| NW / NE | `a-wins` / `b-wins` | a preference |
| W / E | `a-wins-big` / `b-wins-big` | a strong preference (magnitude is rubric signal; both win magnitudes score the same three points) |
| SW / SE | `discard-a` / `discard-b` | eject THAT side permanently, leaving the other untouched |
| S | (empty) | no "both are bad" verdict: the retired `neither-good` ejected both cards, so one malformed card destroyed the good card beside it; a judge facing two bad items discards the worse one and the other comes back |

Center legend: `[ A vs B ]`. Declared in the template so UI stays data-driven:
`output_definition.wheel: {"n": "tie", "ne": "b-wins", ...}` (positions n ne e
se s sw w nw; wheel verdicts must be a subset of `verdict_enum`).

`skip` is an OPERATIONAL action, not a direction: in `verdict_enum` but off the
wheel (separate control); `bin/swiss.py` records NO result — no played count,
no rank, both sides seated first next round. Keyboard: numpad geometry 7/8/9 =
nw/n/ne, 4/6 = w/e, 1/2/3 = sw/s/se.

SingleJudgement renders a vertical axis the same data-driven way (positions
n/ne/se/s): strong-yes / yes / weak / invalid — exact names per template.

## 3. Subjects: idea vs execution

A judgement targets the IDEA (is this proposal worth pursuing?) or the
EXECUTION (is this exact artifact/branch good?):
`output_definition.subjects: ["idea"] | ["execution"] | ["idea", "execution"]`
(absent ⇒ `["execution"]`, legacy single unnamed phase). Multi-subject rubrics
step the judge through subjects in order; ONE pending row resolves exactly
once; each subject writes its own score rows (metric
`judgement.<subject>.verdict` / `.confidence`) under the SAME rating_id.
Subjects are NOT separate pendings.

Execution judgements on branches bind to the exact tested SHA (branch-fix loop
staleness rules unchanged); the branch-fix SingleJudgement-on-execution is the
mandatory per-branch gate — a pair comparison may rank branches but never
substitutes for it. A single execution judgement on a fix branch MUST carry
`{branch_id, tested_sha, validation_id, harness_digest, patch_digest}` in its
score meta; head movement stales it exactly like an approval. Human execution
judgement and the audited release approval remain DISTINCT gates.

## 4. Pipelines: declarative, versioned, immutable

v1 is a SPEC, not an engine. A pipeline names ordered stages, each binding a
subject, a judgement kind, and a rubric (or a platform action). Stored
versioned + immutable once bound; changes create a new version.

    {"name": "branch-fix-review", "version": 1,
     "stages": [
       {"key": "idea-compare",  "subject": "idea",      "judgement": "pair",   "rubric": "pair-idea-wheel-v2"},
       {"key": "author",        "action": "branch_author"},
       {"key": "validate-each", "action": "branch_validation"},
       {"key": "execution-each","subject": "execution", "judgement": "single", "rubric": "single-execution-v1", "foreach": "branch"},
       {"key": "release",       "action": "audited_release"}]}

FAIL-CLOSED RULE: a pipeline whose only execution-subject judgement before a
release action is a PAIR judgement is INVALID (refused at registration).
Domains bind a (pipeline, version); generate/judge consult the binding for
kind + rubric. A generic DAG executor is out of scope.

## 5. Compatibility

- card-prioritizer-v0/v1, pair-wheel-v1 and pair-idea-wheel-v1 are historical;
  never reinterpret stored verdicts. `tie-both-weak` is NOT mapped to anything.
  `bin/swiss.py` refuses a retired verdict outright; `bin/judgement.py` prints
  `VOCABULARY_RESET_NOTICE` on a database holding any of them.
- The vocabulary change RENAMED the rubric rather than bumping its version:
  pair-wheel-v2 is a new rubric at version 1. A name meaning two things by
  version is discoverable only by reading eval_template, and the name is
  hashed into pair_key, so the rename invalidates every stored key —
  deliberately.
- Current seeds: pair-wheel-v2, pair-idea-wheel-v2, single-idea-v1,
  single-execution-v1.
- One normalization helper maps legacy output_definitions to the v2 shape
  (kind=pair, subjects=[execution], no wheel).
- Old ratings render unchanged in the UI (glyph fallback).

Superseded interpretation, kept for legibility: the original wheel read the
vertical axis as JOINT quality ("both matter" up, "both bad" down), producing
`neither-good` and the `a/b-lean-both-invalid` diagonals; now the vertical axis
says what happens to the side the horizontal axis names, and no verdict touches
two items at once. "Up is tie on an important note" is now simply `tie`; a
tie requiring a written note is one config line: per-verdict
`rationale_required`.
