"""Stub activities: all side effects live here (workflows stay deterministic). Each stub prints what it would do and returns canned typed data; its docstring states the real implementation and the secrets it needs. Retry policies are attached in workflow.py."""

from __future__ import annotations

from models import (
    BuildInfo,
    CanaryReport,
    JudgeVerdict,
    ReleaseContext,
    ReleaseRequest,
    WorkOrderBatch,
)
from temporalio import activity


@activity.defn
async def assemble_context(req: ReleaseRequest) -> ReleaseContext:
    """Real: clone/fetch unity-explorer at <commit>, diff against the last released tag, pull linked issues/PRs, incident status from monitoring, prior release outcomes from the WorkOrder store. Needs: read-only GitHub token (decentraland/unity-explorer), monitoring read key, WorkOrder Postgres read."""
    activity.logger.info("assemble_context repo=%s commit=%s", req.repo, req.commit)
    return ReleaseContext(
        repo=req.repo,
        commit=req.commit,
        changelog=[f"stub: commit {req.commit[:12]} touches Explorer/Assets"],
        open_incidents=0,
    )


@activity.defn
async def generate_workorders(ctx: ReleaseContext) -> WorkOrderBatch:
    """Real: run the data-tournaments generation pipeline (or a PydanticAI agent with TemporalDurability, where LM calls become nested activities) to produce typed WorkOrders for build/test/deploy; persist them. Needs: LLM provider key, Langfuse keys, WorkOrder Postgres write. Retries mainly cover transient provider 5xx."""
    activity.logger.info("generate_workorders for %s@%s", ctx.repo, ctx.commit)
    return WorkOrderBatch(
        work_order_ids=["wo-build-001", "wo-smoke-002", "wo-deploy-003"],
        summary="stub: 3 work orders generated",
    )


@activity.defn
async def judging_gate(batch: WorkOrderBatch) -> JudgeVerdict:
    """Real: run the judge tournament over the WorkOrders; emit score + rationale; below-threshold batches fail the gate (rollback without bothering a human). Needs: judge LLM key (config .judge.api_key_env), Langfuse keys."""
    activity.logger.info("judging_gate on %d work orders", len(batch.work_order_ids))
    return JudgeVerdict(passed=True, score=0.92, rationale="stub: judged fine")


@activity.defn
async def sandbox_preflight(batch: WorkOrderBatch) -> str:
    """Real: execute WorkOrders in a throwaway sandbox (nix shell / container) against a scratch clone: compile checks, unit smoke, asset validation; no production credentials. Needs: repo read, a sandbox runner (local or CI)."""
    activity.logger.info("sandbox_preflight: %s", batch.summary)
    return "preflight-ok"


@activity.defn
async def build(req: ReleaseRequest) -> BuildInfo:
    """Real: trigger the unity-explorer build (CI dispatch or self-hosted Unity builder), wait ~30-60 min with heartbeats (generous start_to_close), upload artifacts; idempotent per (repo, commit), re-runs return the cached artifact. Needs: CI dispatch token, Unity license, artifact store write."""
    activity.logger.info("build %s@%s", req.repo, req.commit)
    return BuildInfo(
        artifact_url=f"https://artifacts.example/{req.commit}.tar.zst",
        build_id=f"build-{req.commit[:8]}",
    )


@activity.defn
async def canary(info: BuildInfo) -> CanaryReport:
    """Real: roll the artifact to a canary realm/slice, run synthetic checks, register the deployment with monitoring. Needs: canary deploy credentials, monitoring write key. Deploys are not hammered: a second failure escalates to workflow failure."""
    activity.logger.info("canary deploy of %s", info.build_id)
    return CanaryReport(canary_url="https://canary.example/unity", healthy=True)


@activity.defn
async def check_canary_health(report: CanaryReport) -> bool:
    """Real: query monitoring for error/crash/latency SLOs over the monitor window (the waiting itself is a durable workflow timer, not activity sleep). Needs: monitoring read key."""
    activity.logger.info("check_canary_health %s", report.canary_url)
    return report.healthy


@activity.defn
async def promote(info: BuildInfo) -> str:
    """Real: flip the production pointer / full rollout, tag the release in GitHub, announce via webhook, record provenance; idempotent per build_id. Needs: production deploy credentials, GitHub tag/release write, webhook URLs."""
    activity.logger.info("promote %s to production", info.build_id)
    return f"promoted:{info.build_id}"


@activity.defn
async def rollback(reason: str) -> str:
    """Compensation, also invoked from failure paths: destroy the canary, revert a partial production rollout, mark WorkOrders aborted, notify humans with the reason. Needs: deploy credentials, WorkOrder store write, webhooks."""
    activity.logger.info("rollback: %s", reason)
    return f"rolled-back ({reason})"
