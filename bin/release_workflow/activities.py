"""Side-effecting activities for the release workflow.

Production mode is deliberately fail-closed. It requires an explicit deployment
adapter, its credential, and a different receipt verifier with separate
credentials. Simulation is explicit and produces only simulated evidence.
"""

from __future__ import annotations

import hashlib
import importlib
import os
from typing import Any

from temporalio import activity

from bin import deployment_receipts, workflow_runs
from bin.release_workflow.models import (
    PRODUCTION_MODE,
    SIMULATION_MODE,
    BuildInfo,
    CanaryReport,
    DeploymentEvidence,
    DeploymentReceipt,
    JudgeVerdict,
    PreflightInput,
    ReceiptVerification,
    ReleaseContext,
    ReleaseRequest,
    RunStatusUpdate,
    StageRecord,
    WorkOrderBatch,
)

_PRODUCTION_ADAPTER_OVERRIDE: Any | None = None
_RECEIPT_VERIFIER_OVERRIDE: Any | None = None


def _load_component(config_key: str, override: Any | None) -> Any:
    if override is not None:
        return override
    spec = os.environ.get(config_key, "").strip()
    if not spec or ":" not in spec:
        raise RuntimeError(f"{config_key} must name a configured module:attribute")
    module_name, attribute = spec.rsplit(":", 1)
    if not module_name or not attribute:
        raise RuntimeError(f"{config_key} must name a configured module:attribute")
    return getattr(importlib.import_module(module_name), attribute)


def _deployment_adapter(repo_key: str) -> Any:
    if not os.environ.get("RELEASE_PRODUCTION_CREDENTIAL", "").strip():
        raise RuntimeError("production deployment credential is missing")
    configured_repo = os.environ.get("SHIP_REPO_KEY", "").strip()
    if not configured_repo:
        raise RuntimeError("SHIP_REPO_KEY is required in production mode")
    if configured_repo != repo_key:
        raise RuntimeError(
            f"configured repo key {configured_repo!r} does not match {repo_key!r}"
        )
    return _load_component("RELEASE_PRODUCTION_ADAPTER", _PRODUCTION_ADAPTER_OVERRIDE)


def _receipt_verifier() -> Any:
    if not os.environ.get("RELEASE_VERIFIER_CREDENTIAL", "").strip():
        raise RuntimeError("independent receipt-verifier credential is missing")
    deploy_spec = os.environ.get("RELEASE_PRODUCTION_ADAPTER", "").strip()
    verifier_spec = os.environ.get("RELEASE_RECEIPT_VERIFIER", "").strip()
    if (
        _RECEIPT_VERIFIER_OVERRIDE is _PRODUCTION_ADAPTER_OVERRIDE
        and _RECEIPT_VERIFIER_OVERRIDE is not None
    ) or (deploy_spec and verifier_spec and deploy_spec == verifier_spec):
        raise RuntimeError("deployment adapter and receipt verifier must be separate")
    return _load_component("RELEASE_RECEIPT_VERIFIER", _RECEIPT_VERIFIER_OVERRIDE)


def _require_method(component: Any, name: str) -> Any:
    method = getattr(component, name, None)
    if not callable(method):
        raise RuntimeError(f"configured release component lacks {name}()")
    return method


def _assert_build_binding(req: ReleaseRequest, info: Any) -> BuildInfo:
    if not isinstance(info, BuildInfo):
        raise RuntimeError(
            "production build adapter returned no typed artifact evidence"
        )
    if (
        info.repo_key != req.repo_key
        or info.commit_sha != req.commit_sha
        or info.release_mode != PRODUCTION_MODE
    ):
        raise RuntimeError("build evidence does not match repo, commit, and mode")
    if info.build_id.lower().startswith("dry-run") or not info.artifact_url.strip():
        raise RuntimeError(
            "production build returned dry-run or empty artifact evidence"
        )
    return info


def _assert_canary_binding(info: BuildInfo, report: Any) -> CanaryReport:
    if not isinstance(report, CanaryReport):
        raise RuntimeError("production canary adapter returned no typed evidence")
    if (
        report.repo_key != info.repo_key
        or report.commit_sha != info.commit_sha
        or report.artifact_digest != info.artifact_digest
        or report.release_mode != PRODUCTION_MODE
    ):
        raise RuntimeError("canary evidence does not match repo, commit, and artifact")
    if report.canary_url.lower().startswith("dry-run"):
        raise RuntimeError("production canary returned a dry-run result")
    return report


def _assert_deployment_binding(info: BuildInfo, evidence: Any) -> DeploymentEvidence:
    if not isinstance(evidence, DeploymentEvidence):
        raise RuntimeError(
            "production deploy adapter returned no typed deployment evidence; "
            "a PR-only result is not a deployment"
        )
    if (
        evidence.repo_key != info.repo_key
        or evidence.commit_sha != info.commit_sha
        or evidence.artifact_digest != info.artifact_digest
        or evidence.release_mode != PRODUCTION_MODE
    ):
        raise RuntimeError(
            "deployment evidence does not match repo, commit, and artifact"
        )
    if evidence.deployment_ref.lower().startswith(
        ("dry-run", "simulation", "pr://", "pull-request://")
    ):
        raise RuntimeError(
            "dry-run, simulation, and PR-only results are not deployments"
        )
    return evidence


@activity.defn
async def record_started(req: ReleaseRequest) -> int:
    """Register one exact execution and immutable release identity."""
    info = activity.info()
    run_id = workflow_runs.start(
        temporal_workflow_id=info.workflow_id,
        temporal_run_id=info.workflow_run_id,
        detail={
            "repo_key": req.repo_key,
            "commit_sha": req.commit_sha,
            "project": req.project,
            "requested_by": req.requested_by,
            "release_mode": req.release_mode,
        },
    )
    activity.logger.info(
        "record_started workflow_id=%s run row id=%d", info.workflow_id, run_id
    )
    return run_id


@activity.defn
async def record_stage(rec: StageRecord) -> None:
    """Append once per stable Temporal Activity id across retries."""
    info = activity.info()
    workflow_runs.record_stage(
        rec.run_id,
        stage=rec.stage,
        status=rec.status,
        detail=rec.detail or None,
        event_key=f"temporal-activity-v1:{info.workflow_run_id}:{info.activity_id}",
    )


@activity.defn
async def set_run_status(upd: RunStatusUpdate) -> None:
    """Set a coarse run status; terminal statuses are sticky."""
    workflow_runs.set_status(upd.run_id, upd.status, detail=upd.detail or None)


@activity.defn
async def assemble_context(req: ReleaseRequest) -> ReleaseContext:
    """Assemble real context in production; permit canned context only in simulation."""
    activity.logger.info(
        "assemble_context repo=%s commit=%s project=%r",
        req.repo_key,
        req.commit_sha,
        req.project,
    )
    if req.project:
        from bin import catalog
        from bin.assemble_pack import AssembleError, assemble

        try:
            catalog.get_project(req.project)
            result = assemble(
                req.project,
                objective=f"release {req.repo_key}@{req.commit_sha}",
            )
        except (LookupError, AssembleError) as err:
            if req.release_mode == PRODUCTION_MODE:
                raise RuntimeError("production evidence assembly failed") from err
            note = f"simulation assembly unavailable for {req.project!r}: {err}"
        else:
            return ReleaseContext(
                repo_key=req.repo_key,
                commit_sha=req.commit_sha,
                changelog=[
                    (
                        f"snapshot {result.snapshot_digest} assembled from "
                        f"sources: {', '.join(result.collected_sources)}"
                    )
                ],
                open_incidents=0,
                snapshot_digest=result.snapshot_digest,
                note=f"assembled from catalog project {req.project!r}",
                domain=req.domain,
                release_mode=req.release_mode,
            )
    else:
        if req.release_mode == PRODUCTION_MODE:
            raise RuntimeError("production release requires a catalog project")
        note = "simulation uses canned context because no project was supplied"

    return ReleaseContext(
        repo_key=req.repo_key,
        commit_sha=req.commit_sha,
        changelog=[f"simulation: commit {req.commit_sha[:12]}"],
        open_incidents=0,
        snapshot_digest="",
        note=note,
        domain=req.domain,
        release_mode=req.release_mode,
    )


@activity.defn
async def generate_workorders(ctx: ReleaseContext) -> WorkOrderBatch:
    """Generate real work orders; a stub batch is simulation-only."""
    activity.logger.info("generate_workorders for %s@%s", ctx.repo_key, ctx.commit_sha)
    if not ctx.domain:
        if ctx.release_mode == PRODUCTION_MODE:
            raise RuntimeError("production release requires a generation domain")
        return WorkOrderBatch(
            work_order_ids=["sim-build-001", "sim-smoke-002", "sim-deploy-003"],
            summary="simulation: no generation domain configured",
        )
    from bin.release_workflow.generation_bridge import run_generation

    out = run_generation(ctx.domain)
    return WorkOrderBatch(
        work_order_ids=list(out["work_order_ids"]),
        summary=out["summary"],
        generated=out["generated"],
        errors=out["errors"],
        aborted_reason=out["aborted_reason"],
        unavailable=out["unavailable"],
    )


@activity.defn
async def judging_gate(batch: WorkOrderBatch) -> JudgeVerdict:
    from bin.release_workflow.generation_bridge import gate_verdict

    passed, score, rationale = gate_verdict(
        work_order_ids=list(batch.work_order_ids),
        aborted_reason=batch.aborted_reason,
        unavailable=batch.unavailable,
        errors=batch.errors,
        generated=batch.generated,
    )
    return JudgeVerdict(passed=passed, score=score, rationale=rationale)


@activity.defn
async def sandbox_preflight(preflight: PreflightInput) -> str:
    req = preflight.request
    if req.release_mode == SIMULATION_MODE:
        return "simulation: preflight not executed"
    adapter = _deployment_adapter(req.repo_key)
    result = _require_method(adapter, "preflight")(req, preflight.work_orders)
    if not isinstance(result, str) or not result.strip():
        raise RuntimeError("production preflight adapter returned no evidence")
    if "dry-run" in result.lower() or "not executed" in result.lower():
        raise RuntimeError("production preflight returned a non-executed result")
    return result


@activity.defn
async def build(req: ReleaseRequest) -> BuildInfo:
    if req.release_mode == SIMULATION_MODE:
        digest = hashlib.sha256(
            f"simulation-artifact-v1:{req.repo_key}:{req.commit_sha}".encode()
        ).hexdigest()
        return BuildInfo(
            repo_key=req.repo_key,
            commit_sha=req.commit_sha,
            artifact_digest=digest,
            artifact_url=f"simulation://artifact/{digest}",
            build_id=f"simulation-{req.commit_sha[:12]}",
            release_mode=SIMULATION_MODE,
        )
    adapter = _deployment_adapter(req.repo_key)
    return _assert_build_binding(req, _require_method(adapter, "build")(req))


@activity.defn
async def canary(info: BuildInfo) -> CanaryReport:
    if info.release_mode == SIMULATION_MODE:
        return CanaryReport(
            repo_key=info.repo_key,
            commit_sha=info.commit_sha,
            artifact_digest=info.artifact_digest,
            canary_url="simulation://canary-not-deployed",
            healthy=True,
            release_mode=SIMULATION_MODE,
        )
    adapter = _deployment_adapter(info.repo_key)
    return _assert_canary_binding(info, _require_method(adapter, "canary")(info))


@activity.defn
async def check_canary_health(report: CanaryReport) -> bool:
    if report.release_mode == SIMULATION_MODE:
        return report.healthy
    adapter = _deployment_adapter(report.repo_key)
    healthy = _require_method(adapter, "check_canary_health")(report)
    if not isinstance(healthy, bool):
        raise RuntimeError(
            "production canary health adapter returned no boolean verdict"
        )
    return healthy


@activity.defn
async def promote(info: BuildInfo) -> DeploymentEvidence:
    """Deploy exact artifact; strings and PR-only responses are rejected."""
    if info.release_mode == SIMULATION_MODE:
        provider_digest = hashlib.sha256(
            f"simulation-deployment-v1:{info.artifact_digest}".encode()
        ).hexdigest()
        return DeploymentEvidence(
            repo_key=info.repo_key,
            commit_sha=info.commit_sha,
            artifact_digest=info.artifact_digest,
            deployment_ref="simulation://not-deployed",
            provider_receipt_digest=provider_digest,
            release_mode=SIMULATION_MODE,
        )
    adapter = _deployment_adapter(info.repo_key)
    return _assert_deployment_binding(info, _require_method(adapter, "deploy")(info))


@activity.defn
async def verify_deployment_receipt(
    evidence: DeploymentEvidence,
) -> DeploymentReceipt:
    """Use a separate verifier and persist a receipt bound to this exact run."""
    if evidence.release_mode != PRODUCTION_MODE:
        raise RuntimeError("simulation can never request a deployment receipt")
    verifier = _receipt_verifier()
    verification = _require_method(verifier, "verify")(evidence)
    if not isinstance(verification, ReceiptVerification):
        raise RuntimeError("receipt verifier returned no typed verification")
    if not verification.verified:
        raise RuntimeError("independent receipt verifier rejected deployment evidence")
    info = activity.info()
    return deployment_receipts.record_verified_receipt(
        evidence,
        verification,
        workflow_id=info.workflow_id,
        temporal_run_id=info.workflow_run_id,
    )


@activity.defn
async def rollback(reason: str) -> str:
    """Never claim an unconfigured rollback executed."""
    return f"rollback not executed automatically ({reason})"
