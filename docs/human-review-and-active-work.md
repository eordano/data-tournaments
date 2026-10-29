# Active work and human review

Campaign pages separate Running now, Needs attention, and Completed and handed
off. The priority queue remains available below them. Active cards link to the
work-order trajectory and show recorded status, dispatch time, elapsed minutes,
worker heartbeat and recent agent output. A claimed item without a live scheduler
lease is explicitly waiting for a heartbeat, rather than reported as running.
The work-order page exposes dispatch errors, full recorded output, available
branch diffs and validation logs. Unity checks are filtered to the campaign or
work order and show platform, host, queue position, timestamps and result logs.

A `routed-to-human` dispatch opens a review form. Every signed-in workspace user
can record one of these decisions through the existing authenticated command
boundary:

- Save findings: retain the item in review.
- Create clarified follow-up: atomically create a new campaign with the original
  source snapshots and one finding containing the immutable selected work order,
  clarification and evidence. Open that campaign and start generation explicitly;
  its normal priority and verification flow applies.
- Hand off: require an HTTPS owning-repository/ticket link and evidence. Record
  the handoff locally; this does not send a message or create an external issue.
- Close review: require evidence. This closes the review only, not an upstream
  issue, a code validation or a pull request.

`work_human_review` is an append-only decision ledger. The original dispatch and
judged payload stay immutable. Exact campaign/item/dispatch checks and an
expected latest-review ID reject cross-campaign and stale submissions. A unique
terminal-decision index prevents duplicate resolution. Notes remain editable as
new ledger entries until a terminal decision is recorded. Browser drafts survive
three-second live refreshes. Review history remains in the trajectory, and
follow-up campaigns and owning-repository links remain accessible afterward.

Regression coverage exercises review authorization, stale submissions, required
evidence, safe handoff URLs, preserved follow-up source links, explicit follow-up
start, list transitions, live trajectory access and draft preservation.

## Source evidence

Work-order pages display linked frozen source reports separately from generated
plans. The work order's campaign-scoped finding reference resolves its recorded
tracking links or explicit source ID to campaign snapshots. Reports show original
body/stack trace, safe source links, collection time, source timestamps, labels
and issue state at collection. Markdown links (including Sentry) remain clickable
through the existing sanitized renderer. Live upstream status is not implied.
If a matching snapshot is unavailable, the saved finding is labeled as such;
an unrelated campaign's source reference never resolves to local evidence.
