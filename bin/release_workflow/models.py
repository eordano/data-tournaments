"""Typed payloads shared by workflow, activities, worker, client."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 24 * 3600
DEFAULT_MONITOR_WINDOW_SECONDS = 30 * 60
DEFAULT_RELEASE_TASK_QUEUE = "unity-release"
DEFAULT_RELEASE_VERIFICATION_TASK_QUEUE = "unity-release-verifier"
RELEASE_LAUNCH_CONTRACT_VERSION = 2
RELEASE_START_RESULT_VERSION = 1
RELEASE_START_RESULT_PREFIX = "release-start-result "
PRODUCTION_MODE = "production"
SIMULATION_MODE = "simulation"
RELEASE_MODES = (PRODUCTION_MODE, SIMULATION_MODE)

_REPO_KEY_RE = re.compile(r"[a-z0-9_.-]+/[a-z0-9_.-]+")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

MAX_REPO_KEY_LENGTH = 256
MAX_REQUEST_FIELD_LENGTH = 256
MAX_IDENTITY_LENGTH = 1024
MAX_URL_LENGTH = 4096
MAX_DETAIL_LENGTH = 8192
MAX_JSON_DETAIL_BYTES = 65_536
MAX_JSON_COLLECTION_ITEMS = 256
MAX_WORK_ORDER_IDS = 1024
MAX_RELEASE_STAGES = 256
MAX_COUNT = 1_000_000
MAX_TIMEOUT_SECONDS = 31_536_000


def _require_text(
    value: str,
    label: str,
    maximum: int,
    *,
    allow_empty: bool = False,
    exact: bool = False,
) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be a string")
    if "\x00" in value or len(value) > maximum:
        raise ValueError(f"{label} must be a bounded string without NUL")
    if not allow_empty and not value.strip():
        raise ValueError(f"{label} must be a non-empty bounded string without NUL")
    if exact and value != value.strip():
        raise ValueError(f"{label} must not have surrounding whitespace")


def _require_count(value: int, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be an integer")
    if not 0 <= value <= MAX_COUNT:
        raise ValueError(f"{label} must be between 0 and {MAX_COUNT}")


def _require_timeout(value: float, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a number")
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise ValueError(
            f"{label} must be finite and between 0 and {MAX_TIMEOUT_SECONDS}"
        )


def _require_string_list(
    value: list[str],
    label: str,
    *,
    maximum_items: int,
    maximum_item_length: int,
    exact_items: bool = False,
) -> None:
    if not isinstance(value, list):
        raise TypeError(f"{label} must be a list")
    if len(value) > maximum_items:
        raise ValueError(f"{label} contains too many items")
    for index, item in enumerate(value):
        _require_text(
            item,
            f"{label}[{index}]",
            maximum_item_length,
            exact=exact_items,
        )


def _require_json_detail(value: dict[str, Any] | None, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be a dictionary or None")

    def walk(item: Any, path: str, depth: int) -> None:
        if depth > 8:
            raise ValueError(f"{label} exceeds the maximum nesting depth")
        if item is None or isinstance(item, (bool, int)):
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError(f"{path} must be finite")
            return
        if isinstance(item, str):
            _require_text(item, path, MAX_DETAIL_LENGTH, allow_empty=True)
            return
        if isinstance(item, dict):
            if len(item) > MAX_JSON_COLLECTION_ITEMS:
                raise ValueError(f"{path} contains too many entries")
            for key, nested in item.items():
                _require_text(
                    key,
                    f"{path} key",
                    MAX_REQUEST_FIELD_LENGTH,
                    allow_empty=True,
                )
                walk(nested, f"{path}.{key}", depth + 1)
            return
        if isinstance(item, (list, tuple)):
            if len(item) > MAX_JSON_COLLECTION_ITEMS:
                raise ValueError(f"{path} contains too many items")
            for index, nested in enumerate(item):
                walk(nested, f"{path}[{index}]", depth + 1)
            return
        raise TypeError(f"{path} is not JSON-compatible")

    walk(value, label, 0)
    try:
        encoded = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be canonical JSON data") from exc
    if len(encoded) > MAX_JSON_DETAIL_BYTES:
        raise ValueError(f"{label} exceeds {MAX_JSON_DETAIL_BYTES} encoded bytes")


def _require_repo_key(value: str) -> None:
    _require_text(value, "repo_key", MAX_REPO_KEY_LENGTH, exact=True)
    if not _REPO_KEY_RE.fullmatch(value):
        raise ValueError("repo_key must be a lowercase immutable owner/repository key")
    owner, repository = value.split("/", 1)
    if owner in {".", ".."} or repository in {".", ".."}:
        raise ValueError("repo_key must not contain dot alias segments")


def validate_repo_key(value: str) -> str:
    """Return one canonical owner/repository key or fail closed."""
    _require_repo_key(value)
    return value


def _require_sha(value: str, label: str = "commit_sha") -> None:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 40-character lowercase commit SHA")


def _require_digest(value: str, label: str) -> None:
    if not isinstance(value, str) or not _DIGEST_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-character lowercase sha256 digest")


def receipt_digest_for(
    *,
    workflow_id: str,
    temporal_run_id: str,
    repo_key: str,
    commit_sha: str,
    artifact_digest: str,
    deployment_ref: str,
    provider_receipt_digest: str,
    verified_by: str,
    verification_source: str,
) -> str:
    """Digest every immutable identity in an independently verified receipt."""
    _require_text(workflow_id, "workflow_id", MAX_IDENTITY_LENGTH, exact=True)
    _require_text(temporal_run_id, "temporal_run_id", MAX_IDENTITY_LENGTH, exact=True)
    _require_repo_key(repo_key)
    _require_sha(commit_sha)
    _require_digest(artifact_digest, "artifact_digest")
    _require_text(deployment_ref, "deployment_ref", MAX_IDENTITY_LENGTH, exact=True)
    _require_digest(provider_receipt_digest, "provider_receipt_digest")
    _require_text(verified_by, "verified_by", MAX_REQUEST_FIELD_LENGTH, exact=True)
    _require_text(
        verification_source,
        "verification_source",
        MAX_IDENTITY_LENGTH,
        exact=True,
    )
    payload = {
        "artifact_digest": artifact_digest,
        "commit_sha": commit_sha,
        "deployment_ref": deployment_ref,
        "provider_receipt_digest": provider_receipt_digest,
        "repo_key": repo_key,
        "temporal_run_id": temporal_run_id,
        "verification_source": verification_source,
        "verified_by": verified_by,
        "workflow_id": workflow_id,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def workflow_id_for(
    repo_key: str, commit_sha: str, launch_generation: str | None = None
) -> str:
    """Return an exact release identity."""
    _require_repo_key(repo_key)
    _require_sha(commit_sha)
    base = f"release:{repo_key}:{commit_sha}"
    if launch_generation is None:
        return base
    if not re.fullmatch(r"[0-9a-f]{32}", launch_generation):
        raise ValueError("launch_generation must be 32 lowercase hex characters")
    return f"{base}:ship:{launch_generation}"


@dataclass(frozen=True)
class ReleaseStartResult:
    """Versioned identity returned by the trusted release-start client."""

    version: int
    outcome: str
    workflow_id: str
    temporal_run_id: str

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int):
            raise TypeError("release-start result version must be an integer")
        if self.version != RELEASE_START_RESULT_VERSION:
            raise ValueError("unsupported release-start result version")
        if self.outcome not in {"started", "already-started"}:
            raise ValueError("unsupported release-start outcome")
        _require_text(self.workflow_id, "workflow_id", MAX_IDENTITY_LENGTH, exact=True)
        _require_text(
            self.temporal_run_id,
            "temporal_run_id",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )


@dataclass(frozen=True)
class ReleaseRequest:
    """Immutable release identity and explicit production/simulation intent."""

    repo_key: str
    commit_sha: str
    project: str = ""
    domain: str = ""
    requested_by: str = "unknown"
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    monitor_window_seconds: float = DEFAULT_MONITOR_WINDOW_SECONDS
    release_mode: str = PRODUCTION_MODE

    def __post_init__(self) -> None:
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_text(
            self.project,
            "project",
            MAX_REQUEST_FIELD_LENGTH,
            allow_empty=True,
        )
        _require_text(
            self.domain,
            "domain",
            MAX_REQUEST_FIELD_LENGTH,
            allow_empty=True,
        )
        _require_text(
            self.requested_by,
            "requested_by",
            MAX_REQUEST_FIELD_LENGTH,
            exact=True,
        )
        _require_timeout(self.approval_timeout_seconds, "approval_timeout_seconds")
        _require_timeout(self.monitor_window_seconds, "monitor_window_seconds")
        if self.release_mode not in RELEASE_MODES:
            raise ValueError(f"release_mode must be one of {RELEASE_MODES}")


@dataclass(frozen=True)
class StageResult:
    """One completed stage, accumulated for audit/query."""

    stage: str
    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        _require_text(self.stage, "stage", MAX_REQUEST_FIELD_LENGTH, exact=True)
        _require_text(self.status, "status", MAX_REQUEST_FIELD_LENGTH, exact=True)
        _require_text(self.detail, "detail", MAX_DETAIL_LENGTH, allow_empty=True)


@dataclass(frozen=True)
class StageRecord:
    """Input to record_stage."""

    run_id: int
    stage: str
    status: str
    detail: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.run_id, bool) or not isinstance(self.run_id, int):
            raise TypeError("run_id must be an integer")
        if self.run_id <= 0:
            raise ValueError("run_id must be positive")
        _require_text(self.stage, "stage", MAX_REQUEST_FIELD_LENGTH, exact=True)
        _require_text(self.status, "status", MAX_REQUEST_FIELD_LENGTH, exact=True)
        _require_json_detail(self.detail, "detail")


@dataclass(frozen=True)
class RunStatusUpdate:
    """Input to set_run_status."""

    run_id: int
    status: str
    detail: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.run_id, bool) or not isinstance(self.run_id, int):
            raise TypeError("run_id must be an integer")
        if self.run_id <= 0:
            raise ValueError("run_id must be positive")
        _require_text(self.status, "status", MAX_REQUEST_FIELD_LENGTH, exact=True)
        _require_json_detail(self.detail, "detail")


@dataclass(frozen=True)
class ReleaseContext:
    """Output of assemble_context."""

    repo_key: str
    commit_sha: str
    changelog: list[str] = field(default_factory=list)
    open_incidents: int = 0
    snapshot_digest: str = ""
    note: str = ""
    domain: str = ""
    release_mode: str = PRODUCTION_MODE

    def __post_init__(self) -> None:
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_string_list(
            self.changelog,
            "changelog",
            maximum_items=MAX_JSON_COLLECTION_ITEMS,
            maximum_item_length=MAX_DETAIL_LENGTH,
        )
        _require_count(self.open_incidents, "open_incidents")
        if not isinstance(self.snapshot_digest, str):
            raise TypeError("snapshot_digest must be a string")
        if self.snapshot_digest:
            _require_digest(self.snapshot_digest, "snapshot_digest")
        _require_text(self.note, "note", MAX_DETAIL_LENGTH, allow_empty=True)
        _require_text(
            self.domain,
            "domain",
            MAX_REQUEST_FIELD_LENGTH,
            allow_empty=True,
        )
        if self.release_mode not in RELEASE_MODES:
            raise ValueError(f"release_mode must be one of {RELEASE_MODES}")


@dataclass(frozen=True)
class WorkOrderBatch:
    """Output of generate_workorders."""

    work_order_ids: list[str] = field(default_factory=list)
    summary: str = ""
    generated: int = 0
    errors: int = 0
    aborted_reason: str = ""
    unavailable: str = ""

    def __post_init__(self) -> None:
        _require_string_list(
            self.work_order_ids,
            "work_order_ids",
            maximum_items=MAX_WORK_ORDER_IDS,
            maximum_item_length=MAX_IDENTITY_LENGTH,
            exact_items=True,
        )
        if len(set(self.work_order_ids)) != len(self.work_order_ids):
            raise ValueError("work_order_ids must be unique")
        _require_text(self.summary, "summary", MAX_DETAIL_LENGTH, allow_empty=True)
        _require_count(self.generated, "generated")
        _require_count(self.errors, "errors")
        _require_text(
            self.aborted_reason,
            "aborted_reason",
            MAX_DETAIL_LENGTH,
            allow_empty=True,
        )
        _require_text(
            self.unavailable,
            "unavailable",
            MAX_DETAIL_LENGTH,
            allow_empty=True,
        )


@dataclass(frozen=True)
class JudgeVerdict:
    """Output of judging_gate."""

    passed: bool
    score: float
    rationale: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.passed, bool):
            raise TypeError("passed must be a boolean")
        if isinstance(self.score, bool) or not isinstance(self.score, (int, float)):
            raise TypeError("score must be a number")
        if not math.isfinite(self.score) or not 0 <= self.score <= 1:
            raise ValueError("score must be finite and between 0 and 1")
        _require_text(self.rationale, "rationale", MAX_DETAIL_LENGTH, allow_empty=True)


@dataclass(frozen=True)
class ApprovalDecision:
    """Payload of the human-approval Signal."""

    approved: bool
    approver: str
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.approved, bool):
            raise TypeError("approved must be a boolean")
        _require_text(
            self.approver,
            "approver",
            MAX_REQUEST_FIELD_LENGTH,
            exact=True,
        )
        _require_text(self.reason, "reason", MAX_DETAIL_LENGTH, allow_empty=True)


@dataclass(frozen=True)
class PreflightInput:
    """Bind preflight evidence to the immutable request identity."""

    request: ReleaseRequest
    work_orders: WorkOrderBatch

    def __post_init__(self) -> None:
        if not isinstance(self.request, ReleaseRequest):
            raise TypeError("request must be a ReleaseRequest")
        if not isinstance(self.work_orders, WorkOrderBatch):
            raise TypeError("work_orders must be a WorkOrderBatch")


@dataclass(frozen=True)
class BuildInfo:
    """Artifact evidence bound to one repository commit and release mode."""

    repo_key: str
    commit_sha: str
    artifact_digest: str
    artifact_url: str
    build_id: str
    release_mode: str

    def __post_init__(self) -> None:
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_text(self.artifact_url, "artifact_url", MAX_URL_LENGTH, exact=True)
        _require_text(self.build_id, "build_id", MAX_IDENTITY_LENGTH, exact=True)
        if self.release_mode not in RELEASE_MODES:
            raise ValueError(f"release_mode must be one of {RELEASE_MODES}")


@dataclass(frozen=True)
class CanaryReport:
    """Canary evidence bound to the exact artifact under observation."""

    repo_key: str
    commit_sha: str
    artifact_digest: str
    canary_url: str
    healthy: bool
    release_mode: str

    def __post_init__(self) -> None:
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_text(self.canary_url, "canary_url", MAX_URL_LENGTH, exact=True)
        if not isinstance(self.healthy, bool):
            raise TypeError("healthy must be a boolean")
        if self.release_mode not in RELEASE_MODES:
            raise ValueError(f"release_mode must be one of {RELEASE_MODES}")


@dataclass(frozen=True)
class DeploymentEvidence:
    """Untrusted deployment-provider result awaiting separate verification."""

    repo_key: str
    commit_sha: str
    artifact_digest: str
    deployment_ref: str
    provider_receipt_digest: str
    release_mode: str

    def __post_init__(self) -> None:
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_digest(self.provider_receipt_digest, "provider_receipt_digest")
        _require_text(
            self.deployment_ref,
            "deployment_ref",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )
        if self.release_mode not in RELEASE_MODES:
            raise ValueError(f"release_mode must be one of {RELEASE_MODES}")


@dataclass(frozen=True)
class ReceiptVerification:
    """Independent verifier verdict; only verified=True may mint a receipt."""

    verified: bool
    verified_by: str
    verification_source: str

    def __post_init__(self) -> None:
        if not isinstance(self.verified, bool):
            raise TypeError("verified must be a boolean")
        _require_text(
            self.verified_by,
            "verified_by",
            MAX_REQUEST_FIELD_LENGTH,
            exact=True,
        )
        _require_text(
            self.verification_source,
            "verification_source",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )


@dataclass(frozen=True)
class DeploymentReceipt:
    """Append-only verified receipt bound to one exact Temporal execution."""

    workflow_id: str
    temporal_run_id: str
    repo_key: str
    commit_sha: str
    artifact_digest: str
    deployment_ref: str
    provider_receipt_digest: str
    verified_by: str
    verification_source: str
    receipt_digest: str

    def __post_init__(self) -> None:
        _require_text(self.workflow_id, "workflow_id", MAX_IDENTITY_LENGTH, exact=True)
        _require_text(
            self.temporal_run_id,
            "temporal_run_id",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        _require_digest(self.artifact_digest, "artifact_digest")
        _require_digest(self.provider_receipt_digest, "provider_receipt_digest")
        _require_digest(self.receipt_digest, "receipt_digest")
        _require_text(
            self.deployment_ref,
            "deployment_ref",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )
        _require_text(
            self.verified_by,
            "verified_by",
            MAX_REQUEST_FIELD_LENGTH,
            exact=True,
        )
        _require_text(
            self.verification_source,
            "verification_source",
            MAX_IDENTITY_LENGTH,
            exact=True,
        )
        if self.receipt_digest != receipt_digest_for(
            workflow_id=self.workflow_id,
            temporal_run_id=self.temporal_run_id,
            repo_key=self.repo_key,
            commit_sha=self.commit_sha,
            artifact_digest=self.artifact_digest,
            deployment_ref=self.deployment_ref,
            provider_receipt_digest=self.provider_receipt_digest,
            verified_by=self.verified_by,
            verification_source=self.verification_source,
        ):
            raise ValueError("receipt_digest does not match the receipt identities")

    def projection(self) -> dict[str, str]:
        return {
            "workflow_id": self.workflow_id,
            "temporal_run_id": self.temporal_run_id,
            "repo_key": self.repo_key,
            "commit_sha": self.commit_sha,
            "artifact_digest": self.artifact_digest,
            "deployment_ref": self.deployment_ref,
            "provider_receipt_digest": self.provider_receipt_digest,
            "verified_by": self.verified_by,
            "verification_source": self.verification_source,
            "receipt_digest": self.receipt_digest,
        }


@dataclass(frozen=True)
class ReleaseResult:
    """Terminal workflow result."""

    status: str
    reason: str
    repo_key: str
    commit_sha: str
    artifact_digest: str = ""
    deployment_receipt: DeploymentReceipt | None = None
    stages: list[StageResult] = field(default_factory=list)
    approval: ApprovalDecision | None = None

    def __post_init__(self) -> None:
        if self.status not in {"deployed", "simulated", "failed"}:
            raise ValueError("unsupported release result status")
        _require_text(self.reason, "reason", MAX_DETAIL_LENGTH)
        _require_repo_key(self.repo_key)
        _require_sha(self.commit_sha)
        if not isinstance(self.artifact_digest, str):
            raise TypeError("artifact_digest must be a string")
        if self.artifact_digest:
            _require_digest(self.artifact_digest, "artifact_digest")
        if self.deployment_receipt is not None and not isinstance(
            self.deployment_receipt, DeploymentReceipt
        ):
            raise TypeError("deployment_receipt must be a DeploymentReceipt or None")
        if not isinstance(self.stages, list):
            raise TypeError("stages must be a list")
        if len(self.stages) > MAX_RELEASE_STAGES:
            raise ValueError("stages contains too many items")
        if any(not isinstance(stage, StageResult) for stage in self.stages):
            raise TypeError("stages must contain only StageResult values")
        if self.approval is not None and not isinstance(
            self.approval, ApprovalDecision
        ):
            raise TypeError("approval must be an ApprovalDecision or None")
        if self.status == "deployed":
            if self.deployment_receipt is None:
                raise ValueError("deployed results require a deployment receipt")
            if (
                self.deployment_receipt.repo_key != self.repo_key
                or self.deployment_receipt.commit_sha != self.commit_sha
                or self.deployment_receipt.artifact_digest != self.artifact_digest
            ):
                raise ValueError("deployment receipt does not match release result")
        elif self.deployment_receipt is not None:
            raise ValueError("only deployed results may carry a deployment receipt")
