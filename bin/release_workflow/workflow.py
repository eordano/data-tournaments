"""Durable release workflow with explicit simulation and receipt-gated production.

A production execution reaches done only after an independent verifier persists
an exact deployment receipt. A simulation reaches only the simulated terminal
state and never invokes receipt verification.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from bin.release_workflow import activities
    from bin.release_workflow.models import (
        DEFAULT_RELEASE_VERIFICATION_TASK_QUEUE,
        PRODUCTION_MODE,
        SIMULATION_MODE,
        ApprovalDecision,
        BuildInfo,
        CanaryReport,
        DeploymentEvidence,
        DeploymentReceipt,
        JudgeVerdict,
        PreflightInput,
        ReleaseContext,
        ReleaseRequest,
        ReleaseResult,
        RunStatusUpdate,
        StageRecord,
        StageResult,
        WorkOrderBatch,
    )


def _retry(initial_seconds: int, attempts: int) -> RetryPolicy:
    return RetryPolicy(
        initial_interval=timedelta(seconds=initial_seconds),
        backoff_coefficient=2.0,
        maximum_attempts=attempts,
    )


READ_RETRY = _retry(1, 5)
LM_RETRY = _retry(2, 3)
BUILDISH_RETRY = _retry(5, 3)
DEPLOY_RETRY = _retry(5, 2)
ROLLBACK_RETRY = _retry(2, 5)
PROJECTION_RETRY = _retry(1, 5)

STUB_TIMEOUT = timedelta(seconds=30)
PROJECTION_TIMEOUT = timedelta(seconds=10)


@workflow.defn
class UnityReleaseWorkflow:
    def __init__(self) -> None:
        self._approval: ApprovalDecision | None = None
        self._stages: list[StageResult] = []
        self._current_stage: str = "created"
        self._projection_run_id: int | None = None

    @workflow.signal
    def submit_approval(self, decision: ApprovalDecision) -> None:
        if self._approval is None:
            self._approval = decision

    @workflow.query
    def current_stage(self) -> str:
        return self._current_stage

    @workflow.query
    def stage_results(self) -> list[StageResult]:
        return self._stages

    @workflow.run
    async def run(self, req: ReleaseRequest) -> ReleaseResult:
        try:
            self._projection_run_id = await self._run(
                "record_started",
                activities.record_started,
                req,
                PROJECTION_RETRY,
                timeout=PROJECTION_TIMEOUT,
            )

            ctx: ReleaseContext = await self._run(
                "assemble_context", activities.assemble_context, req, READ_RETRY
            )
            await self._record(
                "assemble_context",
                "ok",
                ctx.note or f"{len(ctx.changelog)} changelog entries",
                projection_detail={
                    "repo_key": ctx.repo_key,
                    "commit_sha": ctx.commit_sha,
                    "snapshot_digest": ctx.snapshot_digest,
                    "release_mode": ctx.release_mode,
                    "note": ctx.note,
                },
            )

            batch: WorkOrderBatch = await self._run(
                "generate_workorders", activities.generate_workorders, ctx, LM_RETRY
            )
            await self._record("generate_workorders", "ok", batch.summary)

            verdict: JudgeVerdict = await self._run(
                "judging_gate", activities.judging_gate, batch, LM_RETRY
            )
            if not verdict.passed:
                await self._record("judging_gate", "failed", verdict.rationale)
                return await self._roll_back(
                    req, f"judging gate failed: {verdict.rationale}"
                )
            await self._record("judging_gate", "ok", f"score={verdict.score}")

            self._current_stage = "awaiting_approval"
            await self._set_projection_status("awaiting-approval")
            try:
                await workflow.wait_condition(
                    lambda: self._approval is not None,
                    timeout=timedelta(seconds=req.approval_timeout_seconds),
                )
            except asyncio.TimeoutError:
                await self._record("approval", "failed", "timed out")
                return await self._roll_back(req, "approval timed out — auto-rejected")

            assert self._approval is not None
            if not self._approval.approved:
                await self._record(
                    "approval",
                    "failed",
                    f"rejected by {self._approval.approver}: {self._approval.reason}",
                )
                return await self._roll_back(
                    req,
                    f"rejected by {self._approval.approver}: {self._approval.reason}",
                )
            await self._set_projection_status("running")
            await self._record(
                "approval", "ok", f"approved by {self._approval.approver}"
            )

            preflight = await self._run(
                "sandbox_preflight",
                activities.sandbox_preflight,
                PreflightInput(request=req, work_orders=batch),
                BUILDISH_RETRY,
            )
            await self._record("sandbox_preflight", "ok", preflight)

            info: BuildInfo = await self._run(
                "build", activities.build, req, BUILDISH_RETRY
            )
            artifact_detail = {
                "repo_key": info.repo_key,
                "commit_sha": info.commit_sha,
                "artifact_digest": info.artifact_digest,
                "build_id": info.build_id,
                "artifact_url": info.artifact_url,
                "release_mode": info.release_mode,
            }
            await self._record(
                "build", "ok", info.build_id, projection_detail=artifact_detail
            )

            report: CanaryReport = await self._run(
                "canary", activities.canary, info, DEPLOY_RETRY
            )
            await self._record(
                "canary",
                "ok",
                report.canary_url,
                projection_detail={
                    "repo_key": report.repo_key,
                    "commit_sha": report.commit_sha,
                    "artifact_digest": report.artifact_digest,
                    "canary_url": report.canary_url,
                    "release_mode": report.release_mode,
                },
            )

            self._current_stage = "monitor_window"
            await asyncio.sleep(req.monitor_window_seconds)
            healthy: bool = await self._run(
                "monitor_window", activities.check_canary_health, report, READ_RETRY
            )
            if not healthy:
                await self._record("monitor_window", "failed", "canary unhealthy")
                return await self._roll_back(
                    req, "canary unhealthy after monitor window"
                )
            await self._record("monitor_window", "ok", "canary healthy")

            evidence: DeploymentEvidence = await self._run(
                "deploy", activities.promote, info, BUILDISH_RETRY
            )
            await self._record(
                "deploy",
                "simulated" if req.release_mode == SIMULATION_MODE else "ok",
                evidence.deployment_ref,
                projection_detail={
                    "repo_key": evidence.repo_key,
                    "commit_sha": evidence.commit_sha,
                    "artifact_digest": evidence.artifact_digest,
                    "deployment_ref": evidence.deployment_ref,
                    "provider_receipt_digest": evidence.provider_receipt_digest,
                    "release_mode": evidence.release_mode,
                },
            )

            if req.release_mode == SIMULATION_MODE:
                self._current_stage = "simulated"
                await self._set_projection_status(
                    "simulated",
                    detail={
                        "result": "simulated",
                        "repo_key": req.repo_key,
                        "commit_sha": req.commit_sha,
                        "artifact_digest": info.artifact_digest,
                        "release_mode": SIMULATION_MODE,
                    },
                )
                return ReleaseResult(
                    status="simulated",
                    reason="simulation completed; nothing was deployed",
                    repo_key=req.repo_key,
                    commit_sha=req.commit_sha,
                    artifact_digest=info.artifact_digest,
                    deployment_receipt=None,
                    stages=self._stages,
                    approval=self._approval,
                )

            if req.release_mode != PRODUCTION_MODE:
                raise RuntimeError("unknown release mode reached deployment")

            receipt: DeploymentReceipt = await self._run(
                "verify_deployment_receipt",
                activities.verify_deployment_receipt,
                evidence,
                READ_RETRY,
                task_queue=DEFAULT_RELEASE_VERIFICATION_TASK_QUEUE,
            )
            execution = workflow.info()
            if (
                receipt.workflow_id != execution.workflow_id
                or receipt.temporal_run_id != execution.run_id
                or receipt.repo_key != req.repo_key
                or receipt.commit_sha != req.commit_sha
                or receipt.artifact_digest != info.artifact_digest
            ):
                raise RuntimeError(
                    "verified receipt does not match this execution, request, "
                    "and built artifact"
                )
            await self._record(
                "verify_deployment_receipt",
                "ok",
                receipt.receipt_digest,
                projection_detail=receipt.projection(),
            )

            self._current_stage = "deployed"
            await self._set_projection_status(
                "done",
                detail={
                    "result": "deployed",
                    "repo_key": req.repo_key,
                    "commit_sha": req.commit_sha,
                    "artifact_digest": info.artifact_digest,
                    "release_mode": PRODUCTION_MODE,
                    "deployment_receipt": receipt.projection(),
                },
            )
            return ReleaseResult(
                status="deployed",
                reason="deployment independently verified",
                repo_key=req.repo_key,
                commit_sha=req.commit_sha,
                artifact_digest=info.artifact_digest,
                deployment_receipt=receipt,
                stages=self._stages,
                approval=self._approval,
            )

        except Exception:
            await self._run(
                "failed",
                activities.rollback,
                "workflow failure — compensation was not assumed",
                ROLLBACK_RETRY,
            )
            await self._set_projection_status("failed", detail={"result": "failed"})
            raise

    async def _run(
        self,
        stage: str,
        act: Any,
        arg: Any,
        retry: RetryPolicy,
        *,
        timeout: timedelta = STUB_TIMEOUT,
        task_queue: str | None = None,
    ) -> Any:
        self._current_stage = stage
        options: dict[str, Any] = {
            "start_to_close_timeout": timeout,
            "retry_policy": retry,
        }
        if task_queue is not None:
            options["task_queue"] = task_queue
        return await workflow.execute_activity(act, arg, **options)

    async def _record(
        self,
        stage: str,
        status: str,
        detail: str = "",
        *,
        projection_detail: dict[str, Any] | None = None,
    ) -> None:
        self._stages.append(StageResult(stage=stage, status=status, detail=detail))
        if self._projection_run_id is None:
            return
        merged = dict(projection_detail or {})
        if detail:
            merged.setdefault("summary", detail)
        await self._project(
            activities.record_stage,
            StageRecord(
                run_id=self._projection_run_id,
                stage=stage,
                status=status,
                detail=merged or None,
            ),
        )

    async def _project(self, act: Any, arg: Any) -> None:
        await workflow.execute_activity(
            act,
            arg,
            start_to_close_timeout=PROJECTION_TIMEOUT,
            retry_policy=PROJECTION_RETRY,
        )

    async def _set_projection_status(
        self, status: str, *, detail: dict[str, Any] | None = None
    ) -> None:
        if self._projection_run_id is None:
            return
        await self._project(
            activities.set_run_status,
            RunStatusUpdate(
                run_id=self._projection_run_id, status=status, detail=detail
            ),
        )

    async def _roll_back(self, req: ReleaseRequest, reason: str) -> ReleaseResult:
        detail = await self._run(
            "rolling_back", activities.rollback, reason, ROLLBACK_RETRY
        )
        await self._record("rollback", "not-executed", detail)
        self._current_stage = "failed"
        await self._set_projection_status(
            "failed",
            detail={
                "result": "failed",
                "reason": reason,
                "repo_key": req.repo_key,
                "commit_sha": req.commit_sha,
                "release_mode": req.release_mode,
            },
        )
        return ReleaseResult(
            status="failed",
            reason=reason,
            repo_key=req.repo_key,
            commit_sha=req.commit_sha,
            stages=self._stages,
            approval=self._approval,
        )
