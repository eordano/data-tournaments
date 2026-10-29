"""Client surface for the release workflow (Phoenix/CLI).

Async API: start_release(repo, commit, project="", ...) -> workflow_id (stable);
start_release_result(...) -> versioned workflow + first-execution identity;
get_status(workflow_id) -> {"current_stage", "stage_results"};
send_approval(workflow_id, approved, approver, reason="").

CLI (``python3 -m bin.release_workflow.client``):
    start <repo> <commit> [--project P] [--requested-by WHO] [--approval-timeout S] [--monitor-window S]
    status <workflow_id>
    approve|reject <workflow_id> --approver WHO [--reason R]

Env: TEMPORAL_TARGET (default localhost:7233).
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin.release_workflow.models import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_WINDOW_SECONDS,
    DEFAULT_RELEASE_TASK_QUEUE,
    PRODUCTION_MODE,
    RELEASE_START_RESULT_PREFIX,
    RELEASE_START_RESULT_VERSION,
    SIMULATION_MODE,
    ApprovalDecision,
    ReleaseRequest,
    ReleaseStartResult,
    workflow_id_for,
)
from bin.release_workflow.workflow import UnityReleaseWorkflow

DEFAULT_TARGET = "localhost:7233"
TASK_QUEUE = os.environ.get("RELEASE_TASK_QUEUE", DEFAULT_RELEASE_TASK_QUEUE)

async def _client(target: str | None = None) -> Client:
    return await Client.connect(
        target or os.environ.get("TEMPORAL_TARGET", DEFAULT_TARGET)
    )


def _execution_id(value: Any, *, label: str) -> str:
    """Return one bounded exact Temporal identity or fail closed."""
    if not isinstance(value, str) or value != value.strip():
        raise RuntimeError(f"Temporal {label} is missing or malformed")
    if not value or len(value) > 1024 or "\x00" in value:
        raise RuntimeError(f"Temporal {label} is missing or malformed")
    return value


def _result(
    *, outcome: str, workflow_id: Any, temporal_run_id: Any, expected_id: str
) -> ReleaseStartResult:
    actual_id = _execution_id(workflow_id, label="workflow id")
    if actual_id != expected_id:
        raise RuntimeError(
            f"Temporal returned workflow id {actual_id!r}, expected {expected_id!r}"
        )
    return ReleaseStartResult(
        version=RELEASE_START_RESULT_VERSION,
        outcome=outcome,
        workflow_id=actual_id,
        temporal_run_id=_execution_id(temporal_run_id, label="first execution run id"),
    )


async def start_release_result(
    repo: str,
    commit: str,
    project: str = "",
    *,
    domain: str = "",
    requested_by: str = "client",
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    monitor_window_seconds: float = DEFAULT_MONITOR_WINDOW_SECONDS,
    release_mode: str = PRODUCTION_MODE,
    task_queue: str = TASK_QUEUE,
    idempotent: bool = False,
    launch_generation: str | None = None,
    client: Client | None = None,
) -> ReleaseStartResult:
    """Start and return the exact workflow/first-execution identity.

    Idempotent recovery accepts only the run id carried by Temporal's exact
    ``WorkflowAlreadyStartedError`` for this workflow id.
    """
    client = client or await _client()
    wf_id = workflow_id_for(repo, commit, launch_generation)
    try:
        handle = await client.start_workflow(
            UnityReleaseWorkflow.run,
            ReleaseRequest(
                repo_key=repo,
                commit_sha=commit,
                project=project,
                domain=domain,
                requested_by=requested_by,
                approval_timeout_seconds=approval_timeout_seconds,
                monitor_window_seconds=monitor_window_seconds,
                release_mode=release_mode,
            ),
            id=wf_id,
            task_queue=task_queue,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except WorkflowAlreadyStartedError as exc:
        if not idempotent:
            raise
        exception_workflow_id = getattr(exc, "workflow_id", None)
        if exception_workflow_id is None:
            raise RuntimeError(
                "Temporal duplicate-start error omitted the workflow id"
            ) from exc
        return _result(
            outcome="already-started",
            workflow_id=exception_workflow_id,
            temporal_run_id=getattr(exc, "run_id", None),
            expected_id=wf_id,
        )
    return _result(
        outcome="started",
        workflow_id=getattr(handle, "id", None),
        temporal_run_id=getattr(handle, "first_execution_run_id", None),
        expected_id=wf_id,
    )


async def start_release(
    repo: str,
    commit: str,
    project: str = "",
    *,
    domain: str = "",
    requested_by: str = "client",
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    monitor_window_seconds: float = DEFAULT_MONITOR_WINDOW_SECONDS,
    release_mode: str = PRODUCTION_MODE,
    task_queue: str = TASK_QUEUE,
    idempotent: bool = False,
    launch_generation: str | None = None,
    client: Client | None = None,
) -> str:
    """Return the deterministic workflow id (the stable public API)."""
    result = await start_release_result(
        repo,
        commit,
        project,
        domain=domain,
        requested_by=requested_by,
        approval_timeout_seconds=approval_timeout_seconds,
        monitor_window_seconds=monitor_window_seconds,
        release_mode=release_mode,
        task_queue=task_queue,
        idempotent=idempotent,
        launch_generation=launch_generation,
        client=client,
    )
    return result.workflow_id

async def get_status(
    workflow_id: str, *, client: Client | None = None
) -> dict[str, Any]:
    """Query the LIVE execution (workflow_run is the read model for listing/history)."""
    client = client or await _client()
    handle = client.get_workflow_handle_for(UnityReleaseWorkflow.run, workflow_id)
    current = await handle.query(UnityReleaseWorkflow.current_stage)
    stages = await handle.query(UnityReleaseWorkflow.stage_results)
    return {
        "workflow_id": workflow_id,
        "current_stage": current,
        "stage_results": [dataclasses.asdict(s) for s in stages],
    }

async def send_approval(
    workflow_id: str,
    approved: bool,
    approver: str,
    reason: str = "",
    *,
    client: Client | None = None,
) -> None:
    """Human-approval Signal; first decision wins."""
    client = client or await _client()
    handle = client.get_workflow_handle_for(UnityReleaseWorkflow.run, workflow_id)
    await handle.signal(
        UnityReleaseWorkflow.submit_approval,
        ApprovalDecision(approved=approved, approver=approver, reason=reason),
    )

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python3 -m bin.release_workflow.client",
        description="Start / inspect / approve unity release workflows.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("start", help="start a release workflow")
    sp.add_argument("repo")
    sp.add_argument("commit")
    sp.add_argument("--project", default="", help="catalog project for real assembly")
    sp.add_argument(
        "--domain",
        default="",
        help="generation domain: when set, generate_workorders runs the real "
        "pipeline instead of the labeled stub",
    )
    sp.add_argument("--requested-by", default="cli")
    sp.add_argument("--approval-timeout", type=float, default=DEFAULT_APPROVAL_TIMEOUT_SECONDS)
    sp.add_argument(
        "--idempotent",
        action="store_true",
        help="treat the deterministic workflow id already existing as success",
    )
    sp.add_argument(
        "--launch-generation",
        help="durable 32-hex ship generation (gateway-owned; retries reuse it)",
    )
    sp.add_argument("--monitor-window", type=float, default=DEFAULT_MONITOR_WINDOW_SECONDS)
    sp.add_argument(
        "--simulate", action="store_true",
        help="run explicit simulation; it can never project shipped",
    )
    sp.add_argument("--task-queue", default=TASK_QUEUE)

    st = sub.add_parser("status", help="query current_stage + stage_results")
    st.add_argument("workflow_id")

    for name, approved in (("approve", True), ("reject", False)):
        ap = sub.add_parser(name, help=f"{name} a pending release")
        ap.add_argument("workflow_id")
        ap.add_argument("--approver", required=True)
        ap.add_argument("--reason", default="")
        ap.set_defaults(approved=approved)

    return p

async def _amain(args: argparse.Namespace) -> None:
    if args.cmd == "start":
        result = await start_release_result(
            args.repo,
            args.commit,
            args.project,
            domain=args.domain,
            requested_by=args.requested_by,
            approval_timeout_seconds=args.approval_timeout,
            idempotent=args.idempotent,
            launch_generation=args.launch_generation,
            monitor_window_seconds=args.monitor_window,
            release_mode=SIMULATION_MODE if args.simulate else PRODUCTION_MODE,
            task_queue=args.task_queue,
        )
        print(
            RELEASE_START_RESULT_PREFIX
            + json.dumps(dataclasses.asdict(result), sort_keys=True, separators=(",", ":"))
        )
    elif args.cmd == "status":
        print(json.dumps(await get_status(args.workflow_id), indent=2))
    else:
        await send_approval(
            args.workflow_id, args.approved, args.approver, args.reason
        )
        print(f"{args.cmd}ed {args.workflow_id} as {args.approver}")

def main() -> None:
    asyncio.run(_amain(_build_parser().parse_args()))

if __name__ == "__main__":
    main()
