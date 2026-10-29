"""Mutation-focused tests for release serialization and execution boundaries."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

from bin import branch_ship
from bin.release_workflow.models import (
    MAX_JSON_COLLECTION_ITEMS,
    MAX_RELEASE_STAGES,
    MAX_WORK_ORDER_IDS,
    PRODUCTION_MODE,
    ApprovalDecision,
    BuildInfo,
    CanaryReport,
    DeploymentEvidence,
    DeploymentReceipt,
    JudgeVerdict,
    ReceiptVerification,
    ReleaseContext,
    ReleaseRequest,
    ReleaseResult,
    ReleaseStartResult,
    RunStatusUpdate,
    StageRecord,
    StageResult,
    WorkOrderBatch,
    receipt_digest_for,
    validate_repo_key,
)

REPO = "acme/widget"
COMMIT = "a" * 40
ARTIFACT = hashlib.sha256(b"artifact").hexdigest()
PROVIDER = hashlib.sha256(b"provider").hexdigest()
WORKFLOW_ID = f"release:{REPO}:{COMMIT}"
RUN_ID = "run-exact"


def _request(**overrides):
    values = {
        "repo_key": REPO,
        "commit_sha": COMMIT,
        "project": "catalog",
        "domain": "release",
        "requested_by": "alice",
        "approval_timeout_seconds": 60,
        "monitor_window_seconds": 0.000001,
        "release_mode": PRODUCTION_MODE,
    }
    values.update(overrides)
    return ReleaseRequest(**values)


def _build(**overrides):
    values = {
        "repo_key": REPO,
        "commit_sha": COMMIT,
        "artifact_digest": ARTIFACT,
        "artifact_url": f"artifact://sha256/{ARTIFACT}",
        "build_id": "build-1",
        "release_mode": PRODUCTION_MODE,
    }
    values.update(overrides)
    return BuildInfo(**values)


def _evidence(**overrides):
    values = {
        "repo_key": REPO,
        "commit_sha": COMMIT,
        "artifact_digest": ARTIFACT,
        "deployment_ref": "deploy://production/1",
        "provider_receipt_digest": PROVIDER,
        "release_mode": PRODUCTION_MODE,
    }
    values.update(overrides)
    return DeploymentEvidence(**values)


def _receipt(
    *,
    workflow_id: str = WORKFLOW_ID,
    temporal_run_id: str = RUN_ID,
    **overrides,
):
    values = {
        "workflow_id": workflow_id,
        "temporal_run_id": temporal_run_id,
        "repo_key": REPO,
        "commit_sha": COMMIT,
        "artifact_digest": ARTIFACT,
        "deployment_ref": "deploy://production/1",
        "provider_receipt_digest": PROVIDER,
        "verified_by": "independent-release-consumer",
        "verification_source": "provider-api:deployment-1",
    }
    values.update(overrides)
    values["receipt_digest"] = receipt_digest_for(**values)
    return DeploymentReceipt(**values)


def _invalid_receipt(field: str, value: str):
    values = {
        "workflow_id": WORKFLOW_ID,
        "temporal_run_id": RUN_ID,
        "repo_key": REPO,
        "commit_sha": COMMIT,
        "artifact_digest": ARTIFACT,
        "deployment_ref": "deploy://production/1",
        "provider_receipt_digest": PROVIDER,
        "verified_by": "independent-release-consumer",
        "verification_source": "provider-api:deployment-1",
        "receipt_digest": "f" * 64,
    }
    values[field] = value
    return DeploymentReceipt(**values)


@pytest.mark.parametrize(
    "repo_key",
    [
        "../repo",
        "./repo",
        "acme/..",
        "acme/.",
        "Acme/Widget",
        "acme/widget/alias",
        f"{'a' * 256}/repo",
    ],
)
def test_repo_key_rejects_case_alias_segments_and_oversize(repo_key):
    with pytest.raises((TypeError, ValueError)):
        validate_repo_key(repo_key)


@pytest.mark.parametrize(
    "factory",
    [
        lambda value: _request(project=value),
        lambda value: _request(domain=value),
        lambda value: _request(requested_by=value),
        lambda value: ReleaseContext(
            repo_key=REPO, commit_sha=COMMIT, changelog=[value]
        ),
        lambda value: ReleaseContext(repo_key=REPO, commit_sha=COMMIT, note=value),
        lambda value: ReleaseContext(repo_key=REPO, commit_sha=COMMIT, domain=value),
        lambda value: ReleaseContext(
            repo_key=REPO, commit_sha=COMMIT, snapshot_digest=value
        ),
        lambda value: WorkOrderBatch(work_order_ids=[value]),
        lambda value: WorkOrderBatch(summary=value),
        lambda value: WorkOrderBatch(aborted_reason=value),
        lambda value: WorkOrderBatch(unavailable=value),
        lambda value: StageResult(stage=value, status="ok"),
        lambda value: StageResult(stage="build", status=value),
        lambda value: StageResult(stage="build", status="ok", detail=value),
        lambda value: StageRecord(run_id=1, stage=value, status="ok"),
        lambda value: StageRecord(run_id=1, stage="build", status=value),
        lambda value: StageRecord(
            run_id=1, stage="build", status="ok", detail={"external": value}
        ),
        lambda value: RunStatusUpdate(run_id=1, status=value),
        lambda value: RunStatusUpdate(
            run_id=1, status="running", detail={"external": value}
        ),
        lambda value: ApprovalDecision(approved=True, approver=value),
        lambda value: ApprovalDecision(approved=True, approver="alice", reason=value),
        lambda value: JudgeVerdict(passed=True, score=1.0, rationale=value),
        lambda value: _build(artifact_url=value),
        lambda value: _build(build_id=value),
        lambda value: CanaryReport(
            repo_key=REPO,
            commit_sha=COMMIT,
            artifact_digest=ARTIFACT,
            canary_url=value,
            healthy=True,
            release_mode=PRODUCTION_MODE,
        ),
        lambda value: _evidence(deployment_ref=value),
        lambda value: ReceiptVerification(
            verified=True,
            verified_by=value,
            verification_source="provider-api",
        ),
        lambda value: ReceiptVerification(
            verified=True,
            verified_by="verifier",
            verification_source=value,
        ),
        lambda value: _invalid_receipt("workflow_id", value),
        lambda value: _invalid_receipt("temporal_run_id", value),
        lambda value: _invalid_receipt("deployment_ref", value),
        lambda value: _invalid_receipt("verified_by", value),
        lambda value: _invalid_receipt("verification_source", value),
        lambda value: ReleaseResult(
            status=value,
            reason="failed",
            repo_key=REPO,
            commit_sha=COMMIT,
        ),
        lambda value: ReleaseResult(
            status="failed", reason=value, repo_key=REPO, commit_sha=COMMIT
        ),
        lambda value: ReleaseStartResult(
            version=1,
            outcome=value,
            workflow_id=WORKFLOW_ID,
            temporal_run_id=RUN_ID,
        ),
        lambda value: ReleaseStartResult(
            version=1,
            outcome="started",
            workflow_id=value,
            temporal_run_id=RUN_ID,
        ),
        lambda value: ReleaseStartResult(
            version=1,
            outcome="started",
            workflow_id=WORKFLOW_ID,
            temporal_run_id=value,
        ),
    ],
)
@pytest.mark.parametrize("bad_value", ["external\x00suffix", "x" * 1_000_000])
def test_external_model_strings_reject_nul_and_oversize(factory, bad_value):
    with pytest.raises((TypeError, ValueError)):
        factory(bad_value)


@pytest.mark.parametrize(
    "factory",
    [
        lambda: _request(requested_by="browser\x00admin"),
        lambda: _build(artifact_url="x" * 1_000_000),
        lambda: ReceiptVerification(
            verified=True, verified_by="", verification_source="provider-api"
        ),
        lambda: ReceiptVerification(
            verified=True, verified_by="verifier", verification_source=""
        ),
    ],
)
def test_exact_previously_accepted_boundary_probes_now_refuse(factory):
    with pytest.raises(ValueError):
        factory()


def test_external_collections_and_counts_are_bounded():
    with pytest.raises(ValueError, match="too many"):
        ReleaseContext(
            repo_key=REPO,
            commit_sha=COMMIT,
            changelog=["entry"] * (MAX_JSON_COLLECTION_ITEMS + 1),
        )
    with pytest.raises(ValueError, match="too many"):
        WorkOrderBatch(
            work_order_ids=[
                f"work-order-{index}" for index in range(MAX_WORK_ORDER_IDS + 1)
            ]
        )
    with pytest.raises(ValueError, match="too many"):
        StageRecord(
            run_id=1,
            stage="build",
            status="ok",
            detail={
                f"key-{index}": index for index in range(MAX_JSON_COLLECTION_ITEMS + 1)
            },
        )
    stage = StageResult(stage="build", status="ok")
    with pytest.raises(ValueError, match="too many"):
        ReleaseResult(
            status="failed",
            reason="failed",
            repo_key=REPO,
            commit_sha=COMMIT,
            stages=[stage] * (MAX_RELEASE_STAGES + 1),
        )
    for field in ("generated", "errors"):
        with pytest.raises(ValueError):
            WorkOrderBatch(**{field: -1})
        with pytest.raises(ValueError):
            WorkOrderBatch(**{field: 1_000_001})


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        ("https://github.com/Acme/Widget.GIT", "acme/widget"),
        ("ssh://git@github.com/ACME/WIDGET.git", "acme/widget"),
        ("git@github.com:Acme/Widget.git", "acme/widget"),
    ],
)
def test_trusted_git_origin_is_normalized(origin, expected):
    assert branch_ship._repo_name_from_origin_url(origin) == expected


@pytest.mark.parametrize(
    "origin",
    [
        "https://github.com/../widget.git",
        "https://github.com/acme/../widget.git",
        "https://github.com/group/acme/widget.git",
        "https://github.com/%2e%2e/widget.git",
        "https://github.com/acme/widget.git?ref=attacker",
        "file:///trusted/acme/widget.git",
        "https://github.com/acme/widget.git#alias",
        "x" * 5000,
    ],
)
def test_git_origin_aliases_and_ambiguous_paths_fail_closed(origin):
    assert branch_ship._repo_name_from_origin_url(origin) is None


def _load_workflow(monkeypatch, *, workflow_id: str, run_id: str):
    class Unsafe:
        @staticmethod
        @contextlib.contextmanager
        def imports_passed_through():
            yield

    class FakeWorkflow:
        unsafe = Unsafe()

        @staticmethod
        def defn(value):
            return value

        @staticmethod
        def signal(value):
            return value

        @staticmethod
        def query(value):
            return value

        @staticmethod
        def run(value):
            return value

        @staticmethod
        async def wait_condition(predicate, timeout):
            assert timeout is not None
            assert predicate()

        @staticmethod
        def info():
            return types.SimpleNamespace(
                workflow_id=workflow_id,
                run_id=run_id,
            )

    class RetryPolicy:
        def __init__(self, **_kwargs):
            pass

    temporal = types.ModuleType("temporalio")
    temporal.workflow = FakeWorkflow
    temporal_common = types.ModuleType("temporalio.common")
    temporal_common.RetryPolicy = RetryPolicy

    fake_activities = types.ModuleType("bin.release_workflow.activities")
    for name in (
        "record_started",
        "assemble_context",
        "generate_workorders",
        "judging_gate",
        "sandbox_preflight",
        "build",
        "canary",
        "check_canary_health",
        "promote",
        "verify_deployment_receipt",
        "rollback",
        "record_stage",
        "set_run_status",
    ):
        setattr(fake_activities, name, object())

    import bin.release_workflow as package

    monkeypatch.setitem(sys.modules, "temporalio", temporal)
    monkeypatch.setitem(sys.modules, "temporalio.common", temporal_common)
    monkeypatch.setitem(sys.modules, "bin.release_workflow.activities", fake_activities)
    monkeypatch.setattr(package, "activities", fake_activities, raising=False)

    source = Path(__file__).parents[1] / "bin" / "release_workflow" / "workflow.py"
    spec = importlib.util.spec_from_file_location("_release_boundary_workflow", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipt_workflow_id", "receipt_run_id"),
    [
        ("release:foreign/repo:" + "b" * 40, RUN_ID),
        (WORKFLOW_ID, "foreign-run"),
    ],
)
async def test_workflow_rejects_receipt_from_another_execution(
    monkeypatch, receipt_workflow_id, receipt_run_id
):
    workflow_module = _load_workflow(
        monkeypatch, workflow_id=WORKFLOW_ID, run_id=RUN_ID
    )
    req = _request()
    context = ReleaseContext(
        repo_key=REPO,
        commit_sha=COMMIT,
        changelog=["release"],
        domain="release",
    )
    batch = WorkOrderBatch(work_order_ids=["work-order-1"], generated=1)
    verdict = JudgeVerdict(passed=True, score=1.0, rationale="passed")
    build = _build()
    canary = CanaryReport(
        repo_key=REPO,
        commit_sha=COMMIT,
        artifact_digest=ARTIFACT,
        canary_url="https://canary.example/health",
        healthy=True,
        release_mode=PRODUCTION_MODE,
    )
    evidence = _evidence()
    foreign_receipt = _receipt(
        workflow_id=receipt_workflow_id,
        temporal_run_id=receipt_run_id,
    )
    results = {
        "record_started": 1,
        "assemble_context": context,
        "generate_workorders": batch,
        "judging_gate": verdict,
        "sandbox_preflight": "preflight passed",
        "build": build,
        "canary": canary,
        "monitor_window": True,
        "deploy": evidence,
        "verify_deployment_receipt": foreign_receipt,
        "failed": "rollback not executed",
    }

    release = workflow_module.UnityReleaseWorkflow()
    release._approval = ApprovalDecision(approved=True, approver="reviewer")

    async def run_stage(stage, *_args, **_kwargs):
        return results[stage]

    async def no_projection(*_args, **_kwargs):
        return None

    release._run = run_stage
    release._record = no_projection
    release._set_projection_status = no_projection

    with pytest.raises(RuntimeError, match="does not match this execution"):
        await release.run(req)
