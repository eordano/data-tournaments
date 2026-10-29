# Product

<!-- impeccable:product-schema 1 -->

This record combines explicit product facts supplied for the V2 frontend with
repository evidence. Items labelled Inferred assumption were not confirmed
through a structured product interview and remain open for validation.

## Platform

web

## Users

- The primary user is a technical operator who selects a software project,
  states an improvement goal, and remains accountable for the campaign.
- Collaborators inspect evidence, discuss work, resolve exceptions, and provide
  independent review or final approval according to their role.
- Operators and collaborators use the Phoenix LiveView application as the
  normal control surface; internal command-line tools are implementation and
  recovery mechanisms, not prerequisites for the primary journey.

## Product Purpose

Data Tournaments turns an improvement goal into a bounded, auditable delivery
loop. It gathers real evidence, generates focused work orders, compares and
ranks them pairwise, implements the best current candidates in controlled
microVMs, runs deterministic validation before model review, requests one
meaningful human approval, and merges or upstreams the approved result with a
verified receipt.

Success means a person can start with a project and goal, follow honest progress
in the web UI, intervene only when human judgement is material, and finish with
both a verified upstream outcome and measured learning from successes,
refutations, repairs, and failures.

## Positioning

The product combines three mechanisms that neighboring task runners and agent
dashboards cannot truthfully claim by default:

- Pairwise tournaments turn human and model judgements into an explicit,
  inspectable priority order rather than trusting self-assessed importance.
- A file/SQLite-backed durable state machine preserves bounded work, claims,
  revisions, recovery, and append-only history across worker restarts.
- Immutable provenance, freshness checks, and deterministic-before-LLM gates
  make evidence—not an agent's framing—the authority for review and release.

## Operating Context

- The product is a Phoenix LiveView web application backed by Python workers,
  SQLite ledgers, controlled microVM authoring, deterministic validators,
  pairwise judgement queues, and release workflows.
- The primary V2 opening is the active campaign for the `js-sdk-toolchain`
  project. It reads and continues the real existing campaign data, durable state,
  reviews, branches, and provenance; it is not a fake dashboard or a separate
  project launchpad.
- A campaign begins with a catalogued project, source pin, goal, constraints,
  and a bounded maximum number of improvements. The current hard maximum is 10.
- The normal loop is automatic: collect evidence, form work orders, judge and
  rank, dispatch, implement, validate, review, repair within budget, assemble,
  request approval, and upstream.
- A human is notified when a comparison, false premise, exhausted repair,
  policy exception, or final approval genuinely requires attention. Submitting
  that decision allows the durable worker to resume automatically.
- Collaboration includes campaign membership, role-aware actions, comments,
  notifications, decision history, and provenance attached to evaluations.
- Authoring runs inside microVMs whose internet access is denied by default and
  restricted to an explicit destination allowlist when access is necessary.

## Capabilities and Constraints

### Required capabilities

- Select or register a project and its evidence sources from the web UI.
- State a campaign goal, success criteria, source scope, and bounded work limit.
- Generate evidence-backed work orders without fabricating links, commits,
  traces, validation results, or source material.
- Pairwise judge and rank work orders; route only material ambiguity to people.
- Implement the highest-ranked eligible work in isolated, recoverable microVMs.
- Run ordered deterministic gates before model review, and invalidate stale
  validation whenever the reviewed content changes.
- Bound authoring, review, and repair; preserve residual blockers honestly when
  a budget is exhausted.
- Present one coherent human approval bundle with the exact change, evidence,
  test results, review history, risks, provenance, and upstream destination.
- Merge or upstream only after authorization, then attach a verified receipt to
  the exact repository, commit, artifact, workflow execution, and deployment.
- Feed outcomes into a measured learning loop: classify the mistake, propose a
  prompt/rubric/policy change, replay it against prior examples, and promote it
  only when evidence shows an improvement.

### Non-negotiable constraints

- The complete normal workflow must be operable from the web UI. Manual CLI
  transitions may exist only as explicit administrative recovery tools.
- State transitions resume automatically; people do not manually shepherd each
  lane, gate, review cohort, union, or release stage.
- Work and repair are bounded. The current campaign limit is at most 10 selected
  improvements; the interface must describe that as a current constraint, not
  an eternal product promise.
- VM network access is strictly allowlisted, minimal, and observable.
- Claims, worker liveness, validation freshness, and release completion must be
  described from independently confirmed evidence. A durable claim alone never
  implies that a worker or VM is alive.
- Evaluations and consequential actions always retain actor, identity source,
  source, rubric/protocol, content identity, timestamp, and trace provenance as
  applicable.
- Evidence and audit records remain honest and append-only; missing evidence is
  shown as missing rather than inferred or fabricated.

### Inferred assumptions awaiting confirmation

- Human intervention model: people decide the initial plan, true exceptions,
  and final approval; routine transitions and successful gates are automatic.
- Accessible adaptive web target: the primary journey should remain complete
  with keyboard navigation and on mobile-width web layouts. Exact conformance
  criteria and supported browser/device matrices remain undecided.

## Brand Commitments

- The product name is Data Tournaments.
- Product language must be technically precise, calm, and evidence-led. It must
  distinguish observed facts from projections, simulations, representative
  replays, stale data, and unverified claims.
- Provenance and safety mechanisms are product substance, not decorative trust
  badges. The interface must not imply certainty the engine cannot prove.

## Evidence on Hand

- `README.md` documents the current tournament, sweep, campaign-loop, Langfuse,
  environment, and UI behavior.
- `docs/design/priority-tournament.md` is the design record for pairwise Swiss
  ranking, human/model judgement, dispatch, validation, and learning signals.
- `bin/campaign_automation.py` defines the durable campaign worker, bounded
  selection, automation states, serial microVM dispatch, and human pauses.
- `ui/lib/tournament_ui_web/router.ex` inventories the current web surface.
- `ui/lib/tournament_ui_web/live/` and
  `ui/lib/tournament_ui_web/components/` contain the current journeys, states,
  collaboration controls, judging interface, branch review, and release views.
- `ui/test/tournament_ui_web/` contains behavioral and structural regression
  evidence for those surfaces.
- Runtime ledgers, validation logs, content digests, Langfuse traces, branch
  records, and release receipts are the acceptable sources for operational
  claims when present.
- No customer testimonials, adoption claims, comparative benchmarks, or other
  marketing proof were supplied. Future design work must not invent them.

## Product Principles

1. Ask for intent once, then run. Turn a project and goal into an automatic
   campaign; interrupt people only for decisions that require human authority.
2. Show the work at the decision point. Co-locate rank, evidence, change,
   validation, review, provenance, and risk so approval never requires a tour of
   internal subsystems.
3. Truth outranks momentum. Never call a claim active, a validation fresh, a
   release shipped, or a lesson learned without evidence that proves it.
4. Bound autonomy and preserve recovery. Limit work, network access, review,
   and repair while making every restart, retry, refusal, and residual visible.
5. Learning must earn promotion. Recorded outcomes become candidates for
   improvement only after replay demonstrates a measurable gain.

## Accessibility & Inclusion

- Inferred assumption: keyboard users must be able to complete project
  selection, campaign creation, exception review, collaboration, and final
  approval without relying on pointer-only interactions.
- Inferred assumption: the same primary journey must remain understandable
  and actionable at mobile web widths, including after interruption and resume.
- Status, provenance, freshness, liveness, and validation meaning must never be
  conveyed by color alone. Human-attention events require clear text and
  programmatically announced state changes.
