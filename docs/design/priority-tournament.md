# Priority tournament: pairwise comparison into the implementation queue

*2026-08-27. Design of record for how work orders acquire a priority order and
how that order feeds implementation. Covers the bracket machinery in
`bin/run-tournament.py`, the human queue in `bin/judgement.py` and `/judge`,
the `priority` field on `bin/workorder.py`, and the author/validate/ship
pipeline in `bin/branch_{author,validator,ship}.py`. Sibling to speaches-plus
`06.9-roll-over-beats.md`, which specifies the evidence ladder this feeds.
Supersedes the single-elimination sketch.*

## Why

`WorkOrderDraft` asks the generating model for a `priority` in `P0..P3`: a
self-assessed absolute score from a model that has seen one item and not the
other thirty-two. It is the weakest field on the artifact, and every downstream
scheduling decision rested on it. People and models are unreliable at "how
important, out of ten" and reliable at "which of these two matters more"; and
since review capacity is the binding constraint, the instrument that spends the
least human attention per unit of decided order wins.

The judgements are the product: every comparison is a labelled example of this
team's priorities, collected so that in a month the machine makes the same
calls unaided — as a side effect of work somebody had to do anyway.

## The rule

No item enters the implementation queue without a settled position, and
position is established only by pairwise comparison. The self-assessed
`priority` survives only as something to compare the result against.

## The pairing is Swiss

Single elimination cannot express a tie (common and informative; a binary
bracket breaks every one arbitrarily), needs a power of two (a generation round
produces whatever it produces), and throws away most of what was learned (an
item beaten in round one by the best item reads the same as one beaten by the
worst). Swiss scores instead of eliminating; everything plays every round.

1. Round one is random — no seeding; self-assessed priority is not trusted to
   shape the draw.
2. Football points: win 3, draw 1, loss 0.
3. Later rounds pair on similar standing: sort by matches played ascending,
   then score descending, pair neighbours.
4. Never repeat a pair: a rematch is skipped for the next candidate down. A
   rematch spends attention on an answered question.
5. Rounds run to `⌈log₂N⌉`; the ordering is the final points table.

The judge never sees the score — no points, standings or running rank, only
two items. Standing is a derived view for the queue; showing it would anchor
the next comparison to the last one.

Cost for 33 items (six rounds of ~16 pairings):

| | Comparisons | Yields |
|---|---|---|
| Swiss, full | ~96 | a complete ordering |
| Swiss, stopped at round 3 | ~48 | a coarse ordering, top group identified |
| single elimination | 32 | one winner, no ordering |
| round-robin | 528 | a complete ordering |

Swiss degrades gracefully: stopping early costs resolution, not validity,
because every item has a score after every round; an elimination bracket that
does not finish has decided nothing. Rounds are a dial the campaign sets.

## Discard and skip

Verdict semantics are the contract in
[judgement-wheel-v2.md](judgement-wheel-v2.md) §2. What matters for the
tournament:

- Discard is a verdict, not a loss, and it is per side: `discard-a` /
  `discard-b` on `pair-wheel-v2` eject one item; there is no "both are bad"
  verdict. The retired vocabulary (`incoherent`, `neither-good`, the
  `*-lean-both-invalid` diagonals) ejected both sides, so one malformed card
  destroyed the good card it was drawn against; `bin/swiss.py` refuses those
  names.
- A discarded item leaves the pool immediately, is never paired again, and its
  outstanding judge-queue rows are cancelled. It does not score zero — zero is
  a real position held by items that lost honestly. Discards are reported as
  their own set and are training signal: the generation stage produced
  something it should not have.
- The survivor of a discarded pairing gets no result: no win, no played match,
  keeps its standing. `pairing_order` seats it before every item that has
  played, like a bye, because nothing was established about it.
- `skip` (the eighth verdict on `pair-wheel-v2`, off the wheel) takes the same
  path as bye and discard survivor; `bin/swiss.py` names it once
  (`no_result`): no result row, no played count, no rank, both sides seated
  first next draw. A verdict counted as played but scoring nothing turns an
  unscored rubric into a confident wrong ordering (every item on zero, ranks
  handed out in item-id order) instead of an honestly empty one.

## Match results are keyed to the pair, not to the round

A judgement records `sha256(item_a_content || item_b_content || rubric_id ||
rubric_version)`; the tournament is a derived view over that pool
(`06.9-roll-over-beats.md` §3 one level up). Consequences: the rematch check is
a pool lookup, not a walk of round history; items generated after round two
enter at zero points and nothing already judged is re-asked; a rubric revision
invalidates exactly the matches judged under the old rubric (they degrade to
stale: visible as prior context, no longer contributing points).

## Ties and noise

Draws are first-class, one point each: a statement that the order between two
items does not matter for scheduling, which the queue can use and the
optimizer can learn from.

Intransitivity: Swiss absorbs noisy preference better than a bracket, since an
odd verdict moves an item by one match rather than eliminating it. The LLM
judge plays the same pool in the background; agreement is cheap confirmation,
disagreement identifies the pairs worth a person's second look.

Effort bias: the comparison prompt asks which matters more, never which is
easier; effort is not an input to the pairing, even though the downstream
stage (where fast work visibly completes first) pushes the other way.

## The tournament does not block the queue

Standing is meaningful after every round, so the top group is known long
before the last round; work starts on it while lower pairings are judged.

## The handoff

An item leaves with a position and enters the existing beat ladder: work order
→ `branch_author` (authoring failure or empty diff → REJECT) →
`branch_validator` (red / green / guard in an isolated worktree) →
`branch_ship` (fail-closed; only the approved branch at its exact tested SHA).

Two routing rules the flow needs and lacks:

- Route by work type. `WorkOrder.work_type` distinguishes `bug-fix` /
  `feature` / `change-request` / `refactor` / `investigation`; only
  mechanically-authorable types go to `branch_author`. An investigation at the
  top of the table is a person's next task, not an empty commit.
- A failed item does not block. An item whose beats fail is dequeued with its
  `GateOutcome`, not retried in place — unless the failure was ours (an
  unavailable runner, a `skipped` rung), in which case it returns at the
  standing it earned.

Review is per work order; assembling many accepted work orders into one review
artifact is out of scope.

## The return edge

The beats grade the ordering. An item that won its comparisons and then failed
to compile is a labelled example that the ranking rubric over-valued
something — the signal `bin/optimize.py` consumes; today it learns only from
human pair judgements, with this edge also from what happened when the winner
met a compiler. Symmetrically, an item that sailed through every beat and
turned out trivial is evidence the rubric under-weighted difficulty. Neither
signal may promote a rubric on its own; the promotion gate and its measured
floor are unchanged.

## What exists, what is missing

| Piece | State |
|---|---|
| Swiss engine: rounds, matches, byes, points, standings, no-rematch | ships (`bin/swiss.py`); single-elimination pairing is retired, not left alongside |
| Orchestrator pairing every round through the engine | ships (`run-tournament.py`, reading `swiss.CANONICAL_VERDICT_FOR_OUTCOME`) |
| Human pairwise judge UI with verdicts and rationale | ships (`/judge`) |
| Per-side discard vocabulary | ships (`pair-wheel-v2`: `discard-a`, `discard-b`) |
| Skip that awards no rank | ships (`pair-wheel-v2`: `skip` → `swiss.no_result`) |
| Pair enqueue from a concluded match | ships (`enqueue_for_match`) |
| Pair-keyed judgements, tournament as derived view | ships (`pair_key` on `score` and `pending_judgement`) |
| Tournament built over work orders for a human, not over files for an agent | ships (`generate_cards.py` `work-order` artifacts, domain-scoped) |
| Author → isolated validate → fail-closed ship | ships (`branch_*.py`) |
| Standing carried onto the work order | ships (`bin/dispatch.py` → `WorkOrder.TournamentStanding`) |
| Beat outcome fed back as ranking evidence | ships through the campaign/UI deterministic microVM validator (`deterministic_checks.validate`) |
| Multiplayer: more than one human on one pool | missing — wanted, not designed |
| Reviewer criterion captured, not just the verdict | missing — deferred by decision |

## Open

- Default rounds per campaign: `⌈log₂N⌉` gives a full ordering; the honest
  answer is however much resolution the implementation stage can absorb in a
  cycle — unmeasured.
- Multiplayer: several people judging one pool, weighing in on a comparison
  and overriding an agent's verdict.
- Whether the background LLM judge may fill pairings a human has not reached
  (marked machine-decided) or only advise. Filling completes the table without
  a person but makes the ordering a model's opinion — what the tournament was
  built to stop.
- Capturing the reviewer's criterion as continual learning signal.
