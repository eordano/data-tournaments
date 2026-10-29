"""bin/workflow_runs.py, the Temporal state projection (ADR 0001 section 4 step 6): Temporal stays authoritative; these rows are the LiveView audit surface, written only by Activities."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from bin import workflow_runs as wr
from bin.release_workflow.models import StageRecord

@pytest.fixture
def runs(tmp_data_home):
    wr.init()
    return wr

def _start(runs, wfid="release:unity-explorer:abc123", runid="run-1", **kw):
    return runs.start(
        temporal_workflow_id=wfid, temporal_run_id=runid, **kw
    )

def test_start_is_idempotent_per_execution(runs):
    a = _start(runs)
    b = _start(runs)
    assert a == b
    assert len(runs.get_by_workflow_id("release:unity-explorer:abc123")) == 1

def test_new_temporal_run_id_mints_new_row(runs):
    a = _start(runs, runid="run-1")
    b = _start(runs, runid="run-2")
    assert a != b
    rows = runs.get_by_workflow_id("release:unity-explorer:abc123")
    assert len(rows) == 2
    assert rows[0]["id"] == b

def test_record_stage_appends_only(runs):
    rid = _start(runs)
    runs.record_stage(rid, stage="assemble_context", status="ok")
    runs.record_stage(rid, stage="judging_gate", status="ok", detail={"quorum": 3})
    hist = runs.get(rid)["stage_history"]
    assert [h["stage"] for h in hist] == ["assemble_context", "judging_gate"]
    assert hist[1]["detail"] == {"quorum": 3}
    assert all("at" in h for h in hist)

def test_record_stage_unknown_run_raises(runs):
    with pytest.raises(KeyError):
        runs.record_stage(999, stage="x", status="ok")


def test_record_stage_retry_key_is_idempotent_after_commit(runs):
    rid = _start(runs)
    kwargs = {
        "stage": "build",
        "status": "ok",
        "detail": {"artifact": "sha256:abc"},
        "event_key": "temporal-activity-v1:run-1:record-build",
    }
    runs.record_stage(rid, **kwargs)
    runs.record_stage(rid, **kwargs)  # retry after the first commit/response loss

    history = runs.get(rid)["stage_history"]
    assert len(history) == 1
    assert history[0]["event_key"] == kwargs["event_key"]


def test_record_stage_same_key_with_different_content_refuses(runs):
    rid = _start(runs)
    key = "temporal-activity-v1:run-1:record-build"
    runs.record_stage(rid, stage="build", status="ok", event_key=key)
    with pytest.raises(ValueError, match="identifies different content"):
        runs.record_stage(rid, stage="build", status="failed", event_key=key)
    assert len(runs.get(rid)["stage_history"]) == 1


def test_legacy_stage_callers_still_append_each_call(runs):
    rid = _start(runs)
    runs.record_stage(rid, stage="legacy", status="ok")
    runs.record_stage(rid, stage="legacy", status="ok")
    history = runs.get(rid)["stage_history"]
    assert len(history) == 2
    assert all("event_key" not in entry for entry in history)


def _load_activities(monkeypatch, initial_info):
    info_box = [initial_info]

    class FakeActivity:
        logger = types.SimpleNamespace(info=lambda *_args, **_kwargs: None)

        @staticmethod
        def defn(fn):
            return fn

        @staticmethod
        def info():
            return info_box[0]

    temporal = types.ModuleType("temporalio")
    temporal.activity = FakeActivity
    monkeypatch.setitem(sys.modules, "temporalio", temporal)
    source = (
        Path(__file__).parents[1] / "bin" / "release_workflow" / "activities.py"
    )
    spec = importlib.util.spec_from_file_location("_release_activities_test", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, info_box


@pytest.mark.asyncio
async def test_activity_retry_uses_stable_run_and_activity_identity(
    runs, monkeypatch
):
    rid = _start(runs)
    info = types.SimpleNamespace(workflow_run_id="run-1", activity_id="record-stage-7")
    activities, info_box = _load_activities(monkeypatch, info)
    record = StageRecord(run_id=rid, stage="build", status="ok")

    await activities.record_stage(record)
    await activities.record_stage(record)
    info_box[0] = types.SimpleNamespace(
        workflow_run_id="run-1", activity_id="record-stage-8"
    )
    await activities.record_stage(record)

    history = runs.get(rid)["stage_history"]
    assert len(history) == 2
    assert [entry["event_key"] for entry in history] == [
        "temporal-activity-v1:run-1:record-stage-7",
        "temporal-activity-v1:run-1:record-stage-8",
    ]

def test_set_status_terminal_stamps_finished_at(runs):
    rid = _start(runs)
    runs.set_status(rid, "awaiting-approval")
    assert runs.get(rid)["finished_at"] is None
    runs.set_status(rid, "rolled-back", detail={"reason": "approval timeout"})
    row = runs.get(rid)
    assert row["status"] == "rolled-back"
    assert row["finished_at"] is not None
    assert row["detail"]["reason"] == "approval timeout"

def test_terminal_status_is_sticky(runs):
    """A late (retried-activity) projection update must not flip a terminal state back to running; mirrors judgement.py's done-flip guard."""
    rid = _start(runs)
    runs.set_status(rid, "done")
    runs.set_status(rid, "running")
    runs.set_status(rid, "failed")
    assert runs.get(rid)["status"] == "done"

def test_list_runs_filters_by_status(runs):
    a = _start(runs, wfid="release:r:1", runid="r1")
    b = _start(runs, wfid="release:r:2", runid="r2")
    runs.set_status(a, "done")
    assert [r["id"] for r in runs.list_runs(status="done")] == [a]
    assert {r["id"] for r in runs.list_runs()} == {a, b}
