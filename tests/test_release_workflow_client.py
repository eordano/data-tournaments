from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from bin.release_workflow.models import (
    RELEASE_START_RESULT_PREFIX,
    RELEASE_START_RESULT_VERSION,
    workflow_id_for,
)


class _DuplicateStart(Exception):
    def __init__(self, *, workflow_id=None, run_id=None):
        self.workflow_id = workflow_id
        self.run_id = run_id
        super().__init__("the deterministic workflow id already exists")


def _handle(workflow_id, run_id):
    return types.SimpleNamespace(id=workflow_id, first_execution_run_id=run_id)


def _load_client_without_temporal(monkeypatch):
    """Load the CLI surface while keeping Temporal out of the default dev shell."""
    temporal = types.ModuleType("temporalio")
    temporal.__path__ = []
    temporal_client = types.ModuleType("temporalio.client")
    temporal_client.Client = object
    temporal_exceptions = types.ModuleType("temporalio.exceptions")
    temporal_exceptions.WorkflowAlreadyStartedError = _DuplicateStart

    temporal_common = types.ModuleType("temporalio.common")

    class WorkflowIDReusePolicy:
        REJECT_DUPLICATE = object()

    temporal_common.WorkflowIDReusePolicy = WorkflowIDReusePolicy
    workflow_module = types.ModuleType("bin.release_workflow.workflow")

    class UnityReleaseWorkflow:
        async def run(self):  # pragma: no cover - identity token only
            pass

    workflow_module.UnityReleaseWorkflow = UnityReleaseWorkflow
    worker_module = types.ModuleType("bin.release_workflow.worker")
    worker_module.TASK_QUEUE = "test-release"

    monkeypatch.setitem(sys.modules, "temporalio", temporal)
    monkeypatch.setitem(sys.modules, "temporalio.client", temporal_client)
    monkeypatch.setitem(sys.modules, "temporalio.common", temporal_common)
    monkeypatch.setitem(sys.modules, "temporalio.exceptions", temporal_exceptions)
    monkeypatch.setitem(sys.modules, "bin.release_workflow.workflow", workflow_module)
    monkeypatch.setitem(sys.modules, "bin.release_workflow.worker", worker_module)

    source = Path(__file__).parents[1] / "bin" / "release_workflow" / "client.py"
    spec = importlib.util.spec_from_file_location("_release_client_test", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_USE_REQUEST_ID = object()


class _FakeClient:
    def __init__(
        self,
        *,
        duplicate: bool = False,
        workflow_id=_USE_REQUEST_ID,
        run_id="run-exact-1",
    ):
        self.duplicate = duplicate
        self.workflow_id = workflow_id
        self.run_id = run_id
        self.calls = []

    async def start_workflow(self, workflow, request, **options):
        self.calls.append((workflow, request, options))
        workflow_id = (
            options["id"] if self.workflow_id is _USE_REQUEST_ID else self.workflow_id
        )
        if self.duplicate:
            raise _DuplicateStart(workflow_id=workflow_id, run_id=self.run_id)
        return _handle(workflow_id, self.run_id)


@pytest.mark.asyncio
async def test_idempotent_start_accepts_the_exact_duplicate(monkeypatch):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _FakeClient(duplicate=True)

    result = await release_client.start_release(
        "acme/widget",
        "a" * 40,
        requested_by="alice",
        idempotent=True,
        client=fake,
    )

    assert result == workflow_id_for("acme/widget", "a" * 40)
    assert len(fake.calls) == 1
    assert fake.calls[0][2]["id"] == result
    assert fake.calls[0][2]["id_reuse_policy"] is (
        release_client.WorkflowIDReusePolicy.REJECT_DUPLICATE
    )


@pytest.mark.asyncio
async def test_versioned_result_carries_temporal_first_execution_run_id(monkeypatch):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _FakeClient(run_id="first-execution-run")

    result = await release_client.start_release_result(
        "acme/widget", "e" * 40, client=fake
    )

    assert result.version == RELEASE_START_RESULT_VERSION
    assert result.outcome == "started"
    assert result.workflow_id == workflow_id_for("acme/widget", "e" * 40)
    assert result.temporal_run_id == "first-execution-run"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_id", "run_id", "message"),
    [
        (None, "run-1", "omitted the workflow id"),
        ("wrong-workflow", "run-1", "expected"),
        (_USE_REQUEST_ID, None, "first execution run id is missing"),
        (_USE_REQUEST_ID, " padded ", "first execution run id is missing"),
    ],
)
async def test_idempotent_duplicate_fails_closed_without_exact_identity(
    monkeypatch, workflow_id, run_id, message
):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _FakeClient(
        duplicate=True,
        workflow_id=workflow_id,
        run_id=run_id,
    )

    with pytest.raises(RuntimeError, match=message):
        await release_client.start_release_result(
            "acme/widget", "f" * 40, idempotent=True, client=fake
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workflow_id", "run_id", "message"),
    [
        ("wrong-workflow", "run-1", "expected"),
        (None, "run-1", "workflow id is missing"),
        (_USE_REQUEST_ID, None, "first execution run id is missing"),
    ],
)
async def test_new_start_fails_closed_without_exact_handle_identity(
    monkeypatch, workflow_id, run_id, message
):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _FakeClient(workflow_id=workflow_id, run_id=run_id)

    with pytest.raises(RuntimeError, match=message):
        await release_client.start_release_result(
            "acme/widget", "0" * 40, client=fake
        )


@pytest.mark.asyncio
async def test_default_start_still_surfaces_duplicate(monkeypatch):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _FakeClient(duplicate=True)

    with pytest.raises(_DuplicateStart):
        await release_client.start_release("acme/widget", "b" * 40, client=fake)


def test_start_cli_exposes_idempotent_recovery_flag(monkeypatch):
    release_client = _load_client_without_temporal(monkeypatch)
    args = release_client._build_parser().parse_args(
        ["start", "acme/widget", "c" * 40, "--idempotent"]
    )
    assert args.idempotent is True


@pytest.mark.asyncio
async def test_start_cli_emits_one_versioned_machine_result(monkeypatch, capsys):
    release_client = _load_client_without_temporal(monkeypatch)
    args = release_client._build_parser().parse_args(
        ["start", "acme/widget", "c" * 40]
    )
    fake = _FakeClient(run_id="cli-first-run")
    original = release_client.start_release_result

    async def invoke(*call_args, **call_kwargs):
        call_kwargs["client"] = fake
        return await original(*call_args, **call_kwargs)

    monkeypatch.setattr(release_client, "start_release_result", invoke)
    await release_client._amain(args)
    line = capsys.readouterr().out.strip()
    assert line.startswith(RELEASE_START_RESULT_PREFIX)
    payload = json.loads(line.removeprefix(RELEASE_START_RESULT_PREFIX))
    assert payload == {
        "outcome": "started",
        "temporal_run_id": "cli-first-run",
        "version": RELEASE_START_RESULT_VERSION,
        "workflow_id": workflow_id_for("acme/widget", "c" * 40),
    }


class _ClosedRunFakeClient:
    """Temporal model: REJECT_DUPLICATE rejects an ID even after it closes."""

    def __init__(self, reject_duplicate):
        self.reject_duplicate = reject_duplicate
        self.workflow_ids = {}
        self.actual_starts = []

    async def start_workflow(self, workflow, request, **options):
        assert options["id_reuse_policy"] is self.reject_duplicate
        workflow_id = options["id"]
        if workflow_id in self.workflow_ids:
            raise _DuplicateStart(
                workflow_id=workflow_id, run_id=self.workflow_ids[workflow_id]
            )
        run_id = f"first-run-{len(self.actual_starts) + 1}"
        self.workflow_ids[workflow_id] = run_id
        self.actual_starts.append(workflow_id)
        return _handle(workflow_id, run_id)


@pytest.mark.asyncio
async def test_closed_run_retry_is_same_but_deliberate_reship_is_new(monkeypatch):
    release_client = _load_client_without_temporal(monkeypatch)
    fake = _ClosedRunFakeClient(
        release_client.WorkflowIDReusePolicy.REJECT_DUPLICATE
    )
    generation_one = "1" * 32
    generation_two = "2" * 32

    first = await release_client.start_release(
        "acme/widget",
        "d" * 40,
        launch_generation=generation_one,
        idempotent=True,
        client=fake,
    )
    recovered = await release_client.start_release_result(
        "acme/widget",
        "d" * 40,
        launch_generation=generation_one,
        idempotent=True,
        client=fake,
    )
    reship = await release_client.start_release(
        "acme/widget",
        "d" * 40,
        launch_generation=generation_two,
        idempotent=True,
        client=fake,
    )

    assert first == recovered.workflow_id
    assert recovered.outcome == "already-started"
    assert recovered.temporal_run_id == "first-run-1"
    assert reship != first
    assert fake.actual_starts == [first, reship]
