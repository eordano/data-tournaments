"""Typed payloads shared by workflow, activities, worker and starter. Plain dataclasses (the default converter restores types); for pydantic WorkOrders switch to `temporalio.contrib.pydantic.pydantic_data_converter` and subclass BaseModel."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ReleaseRequest:
    """workflow_id = release:<repo>:<commit>."""

    repo: str
    commit: str
    requested_by: str = "unknown"
    approval_timeout_seconds: float = 24 * 3600
    monitor_window_seconds: float = 30 * 60

@dataclass
class StageResult:
    """One completed stage, accumulated for audit/query."""

    stage: str
    status: str
    detail: str = ""

@dataclass
class ReleaseContext:
    repo: str
    commit: str
    changelog: list[str] = field(default_factory=list)
    open_incidents: int = 0

@dataclass
class WorkOrderBatch:
    work_order_ids: list[str] = field(default_factory=list)
    summary: str = ""

@dataclass
class JudgeVerdict:
    passed: bool
    score: float
    rationale: str = ""

@dataclass
class ApprovalDecision:
    """Payload of the human-approval Signal (Phoenix/CLI)."""

    approved: bool
    approver: str
    reason: str = ""

@dataclass
class BuildInfo:
    artifact_url: str
    build_id: str

@dataclass
class CanaryReport:
    canary_url: str
    healthy: bool

@dataclass
class ReleaseResult:
    status: str
    reason: str
    repo: str
    commit: str
    stages: list[StageResult] = field(default_factory=list)
    approval: ApprovalDecision | None = None
