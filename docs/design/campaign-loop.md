# Campaign loop: scheduled lanes and a shared control room

Status: IMPLEMENTED CONTRACT (2026-09-04).

Closes the gap between a settled tournament standing and a campaign operated
to a user-gated ship. Based on the observed Unity Explorer bugsweep loop (*The
Campaign Loop*): a ten-lane run where durable files, deterministic gates,
fresh reviews, and a bounded return edge made the work resumable after the
coordinating session ended.

## One durable spine

The judgement SQLite database is the campaign ledger. Python owns schema and
writes; Phoenix is a read model that invokes the Python CLI for mutations.
Production runs the Python schema initializer as a service pre-start, so
additive migrations complete under the same identity and state mount as
Phoenix.

A lane is created only for work whose tournament standing meets the scheduling
threshold. Its work order renders as a contract: base pin, branch and
worktree, allowed paths, test-first instructions, ordered gates, the bounded
review loop, and the at-most-eight-line return shape.

State machine: standing threshold → lane contract → deterministic gates → LLM
review; FAIL returns to the deterministic gates with the same author for
bounded rounds; PASS → validation stamp → union gates → human ship approval →
shipped. Scheduler predicates, not prompt conventions:

1. An LLM evaluation cannot be recorded until every deterministic gate for the
   lane's current content hash is green.
2. A repair stays with the same author, increments the bounded round,
   invalidates prior gate success, and requires a new full evaluation. Earlier
   evaluations remain append-only history.
3. A lane that exhausts its repair budget becomes `stubborn` with its residual
   blockers rather than running indefinitely.
4. A validation stamp names the exact content hash it validated; union and ship
   refuse a lane whose current hash differs.
5. All lane-green work passes a separate union gate before a human can approve
   shipping.

## Provenance is part of an evaluation

An evaluation is invalid without evaluator identity, identity source, protocol
source, rubric name and digest, current work-order binding, verdict, and
timestamp. Blockers are structured records on failed evaluations. Model
identifiers, extended rationale, and Langfuse trace IDs are retained when
supplied in provenance but are not mandatory schema fields; when Langfuse is
configured, the trace ID links from the review history. The author's framing
is context, never evidence; the rubric digest and evaluated work-order
revision are independently addressable.

Mutations keep a fail-closed Python boundary: the authoritative identity is
resolved from `DT_OPERATOR`; caller-supplied fields may confirm it but not
override it. For the browser path, actor and role come from a campaign-scoped
signed session; the UI runs each mutation in a short-lived CLI child with
`DT_OPERATOR` set to that actor and records
`DT_IDENTITY_SOURCE=campaign_invite` in provenance. Owner-issued access codes
expire, are checked against the current collaborator role, and are stored only
as SHA-256 digests.

A missing identity is a refusal before campaign lookup; the human
finding-disposition ledger follows the same rule; neither path falls back to
`anon`. The multi-actor representative fixture runs in a private seed context
with identity source `representative_replay_fixture`; it is not evidence that
those actors authenticated. The representative replay preserves only supplied
Sep 4 facts (Unity Explorer, ten lanes, 109 triaged candidates, five reviewers
plus synthesis, bounded re-review, union validation) and invents no bug titles
or raw-log import.

## Multiplayer control room

`/campaigns/:name` shows the scheduler stage, every lane's
contract/gates/review/freshness, assigned author, full provenance trail, union
and ship gates, and a common activity stream, highlighting one primary next
action. Operators can start an assigned lane, record ordered deterministic
gate evidence, submit independent reviews and synthesis, confirm LLM gates,
validate the fresh lane, assemble the union, record its gates, approve
shipping, and ship; also assign/reassign lanes, return blockers to the author,
comment on a campaign or lane, create collaborator access codes, and
acknowledge notifications. Gate commands are operator instructions; recording
evidence is explicit and never represents an unexecuted command as run.

Comments, assignments, evaluations, and state transitions append activity
rows; relevant collaborators receive notification rows. LiveViews poll the
ledger every five seconds (no PubSub dependency); presence heartbeats expire
after 60 seconds. `DT_OPERATOR` bootstraps the owner, who can create an
expiring access code for a named collaborator, displayed once; redemption
establishes a signed, campaign-scoped browser session, and every mutation
rechecks the current role. URL parameters never select a principal. This is an
environment-and-session-trusted local authorization boundary, not a general
identity provider. Ship approval is a distinct, owner-only, fail-closed human
gate.

## Operator vocabulary

- Representative replay: seeded demonstration state, never raw-log import.
- Waiting: eligible work with a known next action.
- Blocked: a named red gate or structured review blocker.
- Stubborn: the repair cap was reached; human disposition is required.
- Fresh: the validated content hash equals the lane's current content hash.
- Ready for union: all lane gates and the latest full review are green and
  validation is fresh. Not shipped.

## Observed campaign imports

A completed external campaign is imported as observations plus a projection,
not replayed through the mutation API, so import time, importer identity, and
today's stricter state machine are not misrepresented as historical facts.

`campaign_artifact_import` freezes the canonical file manifest, extraction
version, source window, and importing `DT_OPERATOR`. `campaign_observation`
stores direct file/session observations and explicitly derived scheduler
observations. Both are append-only. Projected work orders, gates,
evaluations, validation stamps, and unions link back through
`provenance_json.source_observation_keys`; their `created_at` is import time
and says so in provenance.

The Sep-04 importer additionally:

1. Validates the pin, 18-lane Unity roster, 29-verdict revision chain,
   required artifacts, and all content digests before opening a transaction.
2. Stages a complete project and campaign, validates all foreign keys in the
   same transaction, archives the representative fixture, and swaps the staged
   rows onto the bookmarked route atomically. Re-running the same manifest is
   a no-op; a different manifest refuses to replace observed data.
3. Preserves the real 17-lane 139/139 union as revision 1. The later social
   lane creates an 18-lane revision 2 that remains `gating`: the available
   153/153 run mixed prior-window lanes and cannot prove this union.
4. Never backfills presence or fans historical events out as current
   notifications; one import-complete notification tells the current operator
   that new durable state is available.

The representative seeder refuses any existing campaign whose pin and
work-order provenance do not identify the fixture, and the campaigns index
hides the replay action once the bookmarked campaign exists, so synthetic
comments and notifications cannot mix into observed history.
