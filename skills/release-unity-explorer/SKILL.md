---
name: release-unity-explorer
description: Drive a unity-explorer release candidate through the gated Temporal release workflow — assemble, generate, judge, approve, sandbox-verify, build, canary, monitor, promote or rollback.
version: 0.1.0
---

# Release unity-explorer

Orchestrate one release of github.com:decentraland/unity-explorer from RC ref to promoted (or rolled-back) via the durable release workflow. This skill COORDINATES; it never performs side effects itself. The Temporal workflow's activities do, behind approval gates.

## Required evidence
- Project `unity-explorer` in the catalog with sources: git repo, GitHub releases/tags, Unity Cloud Build.
- RC ref resolvable to a commit; that commit's CI status visible.
- Release policy for the target environment (who may approve, canary budget, monitor window duration).

## Capabilities (allowlist)
- `assemble_pack`, `start_release_workflow`, `inspect_run`, `fetch_artifact`
- Resource reads: all `landscape://*`
- NOT `signal_approval`. Approvals are human-only, via Phoenix.

## Procedure
1. Assemble packs for the RC commit: creator pack (release-notes/work-order generation) and executor pack (verification).
2. `start_release_workflow(project_id, rc_ref)` → `workflow_id = release:unity-explorer:<commit>`. Idempotent: if a workflow for this commit exists, attach to it instead of starting new.
3. Monitor via `inspect_run`. The workflow, not you, enforces the stage sequence (see [runbook](../../docs/runbook.md#run-a-release)): judging gate = tournament reaches quorum; HUMAN APPROVAL is a Signal with a durable timeout → auto-reject; build runs on Unity Cloud; monitor window is a durable timer; reject/timeout/failed monitor → rollback stage → workflow terminates as rolled_back.
4. At each human gate, surface a decision brief to the approver in Phoenix: what changed (cited EvidenceRefs), judging outcomes, sandbox verification report, canary metrics. Never nag beyond the policy's escalation schedule; the durable timer handles absence.
5. On terminal state, produce the release manifest as the audit record: commit, packs, WorkOrders executed, verdicts, approvals (who/when), artifacts, monitor summary.

## Approval boundaries
- Every deploy/promote/rollback stage is workflow-gated. This skill can only observe and assemble briefs. It cannot approve, cannot skip a stage, cannot signal.

## Outputs
- Workflow id, stage-by-stage status reports, final release manifest.

## Failure handling
- Stage failure: report the failing activity's error and artifacts. The workflow's retry policy owns retries, not you.
- Monitor-window regression: the workflow auto-rolls back; your job is the honest post-mortem brief citing the canary evidence.
- Never restart a failed release by deleting history. Start a new workflow for a new RC commit instead.
