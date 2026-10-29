"""Adversarial tests for fail-closed release evidence and receipt binding."""

from __future__ import annotations

import hashlib
import importlib.util
import sqlite3
import sys
import types
from pathlib import Path

import pytest

from bin import deployment_receipts, workflow_runs
from bin.release_workflow.models import (
    PRODUCTION_MODE,
    SIMULATION_MODE,
    BuildInfo,
    CanaryReport,
    DeploymentEvidence,
    PreflightInput,
    ReceiptVerification,
    ReleaseRequest,
    WorkOrderBatch,
)

REPO = "acme/widget"
COMMIT = "a" * 40
ARTIFACT = hashlib.sha256(b"artifact").hexdigest()
PROVIDER = hashlib.sha256(b"provider receipt").hexdigest()


def _load_activities(monkeypatch, *, workflow_id="release:test", run_id="run-1"):
    class FakeActivity:
        logger = types.SimpleNamespace(info=lambda *_args, **_kwargs: None)

        @staticmethod
        def defn(fn):
            return fn

        @staticmethod
        def info():
            return types.SimpleNamespace(
                workflow_id=workflow_id,
                workflow_run_id=run_id,
                activity_id="activity-1",
            )

    temporal = types.ModuleType("temporalio")
    temporal.activity = FakeActivity
    monkeypatch.setitem(sys.modules, "temporalio", temporal)
    source = Path(__file__).parents[1] / "bin" / "release_workflow" / "activities.py"
    spec = importlib.util.spec_from_file_location("_receipt_activities_test", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _request(mode=PRODUCTION_MODE):
    return ReleaseRequest(
        repo_key=REPO,
        commit_sha=COMMIT,
        project="catalog-project",
        domain="release-domain",
        release_mode=mode,
    )


def _build(*, repo=REPO, commit=COMMIT, digest=ARTIFACT):
    return BuildInfo(
        repo_key=repo,
        commit_sha=commit,
        artifact_digest=digest,
        artifact_url=f"artifact://sha256/{digest}",
        build_id="build-123",
        release_mode=PRODUCTION_MODE,
    )


def _evidence(
    *,
    repo=REPO,
    commit=COMMIT,
    digest=ARTIFACT,
    deployment_ref="deploy://production/release-123",
    mode=PRODUCTION_MODE,
):
    return DeploymentEvidence(
        repo_key=repo,
        commit_sha=commit,
        artifact_digest=digest,
        deployment_ref=deployment_ref,
        provider_receipt_digest=PROVIDER,
        release_mode=mode,
    )


def _production_env(monkeypatch):
    monkeypatch.setenv("SHIP_REPO_KEY", REPO)
    monkeypatch.setenv("RELEASE_PRODUCTION_CREDENTIAL", "deployment-secret")
    monkeypatch.setenv("RELEASE_VERIFIER_CREDENTIAL", "verifier-secret")


@pytest.mark.asyncio
async def test_production_refuses_missing_credentials_and_adapter(monkeypatch):
    acts = _load_activities(monkeypatch)
    acts._PRODUCTION_ADAPTER_OVERRIDE = object()

    with pytest.raises(RuntimeError, match="deployment credential is missing"):
        await acts.build(_request())

    monkeypatch.setenv("RELEASE_PRODUCTION_CREDENTIAL", "deployment-secret")
    monkeypatch.setenv("SHIP_REPO_KEY", REPO)
    acts._PRODUCTION_ADAPTER_OVERRIDE = None
    monkeypatch.delenv("RELEASE_PRODUCTION_ADAPTER", raising=False)
    with pytest.raises(RuntimeError, match="RELEASE_PRODUCTION_ADAPTER"):
        await acts.build(_request())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        "promoted:build-123 pr#7",
        _evidence(deployment_ref="pr://acme/widget/7"),
        _evidence(deployment_ref="dry-run://nothing-deployed"),
    ],
)
async def test_production_refuses_pr_only_and_dry_run_deploy_results(
    monkeypatch, result
):
    acts = _load_activities(monkeypatch)
    _production_env(monkeypatch)

    class Adapter:
        def deploy(self, _info):
            return result

    acts._PRODUCTION_ADAPTER_OVERRIDE = Adapter()
    with pytest.raises(RuntimeError, match="PR-only|not deployments"):
        await acts.promote(_build())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_build",
    [
        _build(repo="attacker/widget"),
        _build(commit="b" * 40),
    ],
)
async def test_build_evidence_must_match_repo_and_commit(monkeypatch, bad_build):
    acts = _load_activities(monkeypatch)
    _production_env(monkeypatch)

    class Adapter:
        def build(self, _request):
            return bad_build

    acts._PRODUCTION_ADAPTER_OVERRIDE = Adapter()
    with pytest.raises(RuntimeError, match="does not match repo, commit, and mode"):
        await acts.build(_request())


@pytest.mark.asyncio
async def test_canary_and_deploy_must_match_exact_artifact(monkeypatch):
    acts = _load_activities(monkeypatch)
    _production_env(monkeypatch)

    class Adapter:
        def canary(self, info):
            return CanaryReport(
                repo_key=info.repo_key,
                commit_sha=info.commit_sha,
                artifact_digest="b" * 64,
                canary_url="https://canary.example/health",
                healthy=True,
                release_mode=PRODUCTION_MODE,
            )

        def deploy(self, _info):
            return _evidence(digest="b" * 64)

    acts._PRODUCTION_ADAPTER_OVERRIDE = Adapter()
    with pytest.raises(RuntimeError, match="canary evidence does not match"):
        await acts.canary(_build())
    with pytest.raises(RuntimeError, match="deployment evidence does not match"):
        await acts.promote(_build())


@pytest.mark.asyncio
async def test_simulation_is_explicit_and_cannot_request_receipt(monkeypatch):
    acts = _load_activities(monkeypatch)
    for key in (
        "SHIP_REPO_KEY",
        "RELEASE_PRODUCTION_CREDENTIAL",
        "RELEASE_VERIFIER_CREDENTIAL",
    ):
        monkeypatch.delenv(key, raising=False)
    req = _request(SIMULATION_MODE)

    preflight = await acts.sandbox_preflight(
        PreflightInput(request=req, work_orders=WorkOrderBatch())
    )
    built = await acts.build(req)
    canary = await acts.canary(built)
    evidence = await acts.promote(built)

    assert "simulation" in preflight
    assert built.release_mode == SIMULATION_MODE
    assert canary.canary_url.startswith("simulation://")
    assert evidence.deployment_ref == "simulation://not-deployed"
    with pytest.raises(RuntimeError, match="Simulation|simulation"):
        await acts.verify_deployment_receipt(evidence)


@pytest.mark.asyncio
async def test_verifier_requires_separate_identity_and_credentials(monkeypatch):
    acts = _load_activities(monkeypatch)
    adapter = object()
    acts._PRODUCTION_ADAPTER_OVERRIDE = adapter
    acts._RECEIPT_VERIFIER_OVERRIDE = adapter
    monkeypatch.setenv("SHIP_REPO_KEY", REPO)
    monkeypatch.setenv("RELEASE_PRODUCTION_CREDENTIAL", "deployment-secret")

    with pytest.raises(RuntimeError, match="verifier credential is missing"):
        await acts.verify_deployment_receipt(_evidence())

    monkeypatch.setenv("RELEASE_VERIFIER_CREDENTIAL", "verifier-secret")
    with pytest.raises(RuntimeError, match="must be separate"):
        await acts.verify_deployment_receipt(_evidence())


def _run(detail_repo=REPO, *, workflow_id="release:test", run_id="run-1"):
    workflow_runs.start(
        temporal_workflow_id=workflow_id,
        temporal_run_id=run_id,
        detail={
            "repo_key": detail_repo,
            "commit_sha": COMMIT,
            "release_mode": PRODUCTION_MODE,
        },
    )


def test_verified_receipt_is_exact_idempotent_and_append_only(tmp_data_home):
    _run()
    verification = ReceiptVerification(
        verified=True,
        verified_by="independent-release-consumer",
        verification_source="provider-api:deployment-123",
    )
    first = deployment_receipts.record_verified_receipt(
        _evidence(),
        verification,
        workflow_id="release:test",
        temporal_run_id="run-1",
    )
    second = deployment_receipts.record_verified_receipt(
        _evidence(),
        verification,
        workflow_id="release:test",
        temporal_run_id="run-1",
    )
    assert second == first
    with workflow_runs.dbutil.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE release_deployment_receipt SET repo_key='attacker/repo'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM release_deployment_receipt")


@pytest.mark.parametrize(
    ("workflow_id", "run_id", "repo"),
    [
        ("release:other", "run-1", REPO),
        ("release:test", "other-run", REPO),
        ("release:test", "run-1", "attacker/widget"),
    ],
)
def test_receipt_refuses_mismatched_workflow_run_or_repo(
    tmp_data_home, workflow_id, run_id, repo
):
    _run()
    with pytest.raises(
        sqlite3.IntegrityError, match="does not match an exact production run"
    ):
        deployment_receipts.record_verified_receipt(
            _evidence(repo=repo),
            ReceiptVerification(
                verified=True,
                verified_by="independent-release-consumer",
                verification_source="provider-api:deployment-123",
            ),
            workflow_id=workflow_id,
            temporal_run_id=run_id,
        )


def test_simulation_and_unverified_evidence_cannot_mint_receipt(tmp_data_home):
    _run()
    with pytest.raises(ValueError, match="Simulation|simulation"):
        deployment_receipts.record_verified_receipt(
            _evidence(mode=SIMULATION_MODE),
            ReceiptVerification(
                verified=True,
                verified_by="verifier",
                verification_source="provider-api",
            ),
            workflow_id="release:test",
            temporal_run_id="run-1",
        )
    with pytest.raises(ValueError, match="not independently verified"):
        deployment_receipts.record_verified_receipt(
            _evidence(),
            ReceiptVerification(
                verified=False,
                verified_by="verifier",
                verification_source="provider-api",
            ),
            workflow_id="release:test",
            temporal_run_id="run-1",
        )
