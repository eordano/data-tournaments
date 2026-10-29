"""Campaign scheduler invariants: gates first, fresh review, durable teamwork."""

from __future__ import annotations

import os
import sqlite3

import pytest

from bin import campaign_loop, campaigns, catalog
from bin.workorder import (
    RepoSnapshot,
    TournamentStanding,
    WorkOrderDraft,
    finalize_work_order,
)

@pytest.fixture
def loop_home(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_TOURNAMENTS_HOME", str(tmp_path))
    campaign_loop.init()
    catalog.create_project(name="unity-explorer")
    campaigns.create_campaign(
        project="unity-explorer",
        name="sep-loop",
        kind="bugsweep",
        objective="close the campaign loop",
        base_commit="abc123",
    )
    monkeypatch.setenv("DT_OPERATOR", "lead")
    for user, role in (("lead", "owner"), ("alice", "editor"), ("bob", "reviewer")):
        campaign_loop.add_member("sep-loop", user, role=role, actor="lead")
    return tmp_path

def _work_order(*, rank=1, played=2, points=6):
    return finalize_work_order(
        WorkOrderDraft(
            title="Fix the pinned failure",
            goal="Make the reported failure reproducible and fixed.",
            plan="Write RED, implement the fix, run the gates.",
            work_type="bug-fix",
            files=["src/Allowed.cs", "tests/AllowedTests.cs"],
            acceptance_criteria=["RED fails at the pin", "GREEN passes after the fix"],
        ),
        domain="sep-loop-work",
        created_at="2026-09-04",
        models=["generator-v1"],
        repos=[RepoSnapshot(root="/repo", base_commit="abc123")],
        standing=TournamentStanding(
            rank=rank,
            played=played,
            points=points,
            rounds=2,
            pool_id="pool-1",
        ),
    )

def _provenance(actor="runner", source="test-suite"):
    os.environ["DT_OPERATOR"] = actor
    return {"actor": actor, "source": source, "trace_id": "trace-1"}

def _add_lane_gates(*, minimum_reviewers=2, llm=True):
    os.environ["DT_OPERATOR"] = "lead"
    specs = [(1, "unit", "deterministic", "pytest -q", None)]
    if llm:
        specs += [
            (2, "cohort", "llm", "",
             {"evaluation_role": "reviewer", "minimum_reviewers": minimum_reviewers}),
            (3, "synthesis", "llm", "", {"evaluation_role": "synthesis"}),
        ]
    for ordinal, name, kind, command, config in specs:
        campaign_loop.add_gate_spec(
            "sep-loop", ordinal=ordinal, name=name, gate_kind=kind, command=command,
            config=config, actor="lead",
        )

def _add_union_gates(*names):
    os.environ["DT_OPERATOR"] = "lead"
    for ordinal, name in enumerate(names, 1):
        campaign_loop.add_union_gate_spec("sep-loop", ordinal=ordinal, name=name, actor="lead")

def _schedule(*, lane="lane-a", assignee="alice", max_rounds=3):
    return campaign_loop.schedule_work_order(
        "sep-loop",
        lane,
        _work_order(),
        actor="lead",
        provenance=_provenance("lead", "standings:pool-1"),
        assignee=assignee,
        min_points=3,
        min_played=1,
        max_rank=5,
        max_review_rounds=max_rounds,
    )

def _gate(name, actor="runner", *, lane="lane-a", verdict="PASS"):
    return campaign_loop.record_gate(
        "sep-loop", lane, name, verdict=verdict, actor=actor, provenance=_provenance(actor)
    )

def _evaluate(reviewer, role, *, lane="lane-a", verdict="PASS", blockers=(), source="test-suite"):
    return campaign_loop.record_evaluation(
        "sep-loop",
        lane,
        reviewer=reviewer,
        role=role,
        verdict=verdict,
        blockers=list(blockers),
        rubric_name="protocol-at-pin",
        rubric_digest="sha256:rubric",
        provenance=_provenance(reviewer, source),
    )

def _stamp(*, lane="lane-a", source="test-suite"):
    return campaign_loop.stamp_validation(
        "sep-loop", lane, validated_by="review-lead", provenance=_provenance("review-lead", source)
    )

def _create_union(*, source="test-suite", **kwargs):
    return campaign_loop.create_union(
        "sep-loop", actor="lead", provenance=_provenance("lead", source), **kwargs
    )

def _union_gate(union_id, name):
    return campaign_loop.record_union_gate(
        "sep-loop", union_id, name, verdict="PASS", actor="runner", provenance=_provenance()
    )

def _approve(union_id, approver, **kwargs):
    return campaign_loop.approve_ship(
        "sep-loop", union_id, decision="approve", approver=approver,
        provenance=_provenance(approver), **kwargs,
    )

def _submit_repair(source="test-suite"):
    return campaign_loop.submit_repair(
        "sep-loop", "lane-a", actor="alice", provenance=_provenance("alice", source),
        reuse_latest=True,
    )

def _pass_review(*, lane="lane-a"):
    _gate("unit", lane=lane)
    for reviewer in ("reviewer-1", "reviewer-2"):
        _evaluate(reviewer, "reviewer", lane=lane, source="repo:abc123")
    _evaluate("review-lead", "synthesis", lane=lane, source="repo:abc123")
    _gate("cohort", "scheduler", lane=lane)
    _gate("synthesis", "scheduler", lane=lane)

def _tamper_lane_digest(loop_home, digest):
    with sqlite3.connect(loop_home / "judgements.db") as db:
        db.execute(
            "UPDATE campaign_loop_lane SET current_content_digest=? WHERE lane_key='lane-a'",
            (digest,),
        )

def test_identity_is_environment_authoritative(loop_home, monkeypatch):
    _add_lane_gates()
    monkeypatch.delenv("DT_OPERATOR")
    with pytest.raises(ValueError, match="requires DT_OPERATOR"):
        campaign_loop.schedule_work_order(
            "sep-loop",
            "anonymous",
            _work_order(),
            actor="lead",
            provenance={"actor": "lead", "source": "anonymous-call"},
        )

    monkeypatch.setenv("DT_OPERATOR", "alice")

    with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
        campaign_loop.schedule_work_order(
            "sep-loop",
            "forged-owner",
            _work_order(),
            actor="lead",
            provenance={"actor": "lead", "source": "forged-call"},
        )

    assert not any(
        lane["lane_key"] == "forged-owner"
        for lane in campaign_loop.campaign_state("sep-loop")["lanes"]
    )

def test_deterministic_failures_consume_the_bounded_attempt(loop_home):
    _add_lane_gates(minimum_reviewers=1)
    _schedule(max_rounds=1)

    _gate("unit", verdict="FAIL")

    lane = campaign_loop.get_lane("sep-loop", "lane-a")
    assert lane["current_round"] == 1
    assert lane["status"] == "exhausted"
    with pytest.raises(ValueError, match="must be in repair"):
        _submit_repair()

def test_stamp_refuses_missing_gate_rows_and_missing_synthesis(loop_home):
    _add_lane_gates(minimum_reviewers=1)
    _schedule()
    _gate("unit")
    _evaluate("reviewer-1", "reviewer")
    _evaluate("review-lead", "synthesis")

    with pytest.raises(ValueError, match="required gates have not passed"):
        _stamp()

def test_stamp_refuses_without_pass_synthesis(loop_home):
    _add_lane_gates(llm=False)
    _schedule()
    _gate("unit")

    with pytest.raises(ValueError, match="lacks a PASS synthesis"):
        _stamp()

def test_fail_returns_to_same_lane_then_exhausts_at_bound(loop_home):
    _add_lane_gates(minimum_reviewers=1)
    first = _schedule(assignee="alice", max_rounds=2)
    first_digest = first["current_content_digest"]

    for expected_round in (1, 2):
        _gate("unit")
        for reviewer, role in (("reviewer-1", "reviewer"), ("review-lead", "synthesis")):
            _evaluate(reviewer, role, verdict="FAIL", blockers=["specific blocker"])
        lane = campaign_loop.get_lane("sep-loop", "lane-a")
        assert lane["current_round"] == expected_round
        if expected_round == 1:
            assert lane["status"] == "repair"
            repaired = _submit_repair("campaign-ui")
            assert repaired["id"] == first["id"]
            assert repaired["assignee"] == "alice"
            assert repaired["current_round"] == 2
            assert repaired["current_content_digest"] != first_digest
            assert not campaign_loop.is_fresh("sep-loop", "lane-a")
        else:
            assert lane["status"] == "exhausted"

    with pytest.raises(ValueError, match="must be in repair"):
        _submit_repair()

def test_create_union_with_explicit_lane_keys_refuses_stale_lane(loop_home):
    _add_lane_gates()
    _schedule()
    _pass_review()
    _stamp()
    _add_union_gates("parity-audit")
    _tamper_lane_digest(loop_home, "sha256:changed-before-union")

    with pytest.raises(ValueError, match="lane 'lane-a' is not fresh and ready"):
        _create_union(lane_keys=["lane-a"])

    assert campaign_loop.campaign_state("sep-loop")["unions"] == []

def test_union_gates_refuse_out_of_order(loop_home):
    _add_lane_gates()
    _schedule()
    _pass_review()
    _stamp()
    _add_union_gates("parity-audit", "union-consistency")
    union = _create_union()

    with pytest.raises(
        ValueError,
        match="preceding required union gates have not passed: parity-audit",
    ):
        _union_gate(union["id"], "union-consistency")

    assert campaign_loop.campaign_state("sep-loop")["union_gate_runs"] == []

def test_ship_refuses_lane_changed_after_union_validation(loop_home):
    _add_lane_gates()
    _schedule()
    _pass_review()
    _stamp()
    _add_union_gates("parity-audit", "union-consistency")
    union = _create_union()
    for gate_name in ("parity-audit", "union-consistency"):
        _union_gate(union["id"], gate_name)
    _approve(union["id"], "lead")
    _tamper_lane_digest(loop_home, "sha256:changed-after-union")

    with pytest.raises(ValueError, match="changed after union validation"):
        campaign_loop.ship_union(
            "sep-loop",
            union["id"],
            actor="lead",
            provenance=_provenance("lead"),
        )
    state = campaign_loop.campaign_state("sep-loop")
    assert state["unions"][-1]["status"] == "ready"
    assert campaign_loop.get_lane("sep-loop", "lane-a")["status"] == "ready_for_union"
