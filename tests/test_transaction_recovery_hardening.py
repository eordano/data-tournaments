"""Crash and race boundaries for compound branch-fix state transitions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from bin import dbutil
from bin.workorder import TournamentStanding
from tests.test_branch_validator import _seed_pairs
from tests.test_fix_branches import (
    _commit,
    _git,
    _make_repo,
    _policy,
    _seed_workorder_ref,
    _validate_current,
)


@pytest.fixture
def approved_candidate(tmp_data_home, tmp_path, monkeypatch):
    from bin import catalog, fix_branches

    monkeypatch.setenv("DT_OPERATOR", "changeme")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "test-session")
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "fix/atomic-review")
    head = _commit(repo, "fix.txt", "safe fix\n", "fix: candidate")
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), "fix/atomic-review")
    validation_id = _validate_current(fix_branches, branch_id)
    _policy(catalog)
    return fix_branches, repo, branch_id, head, validation_id


def _approval_counts(branch_id: int) -> tuple[int, int]:
    with dbutil.connect() as conn:
        events = conn.execute("SELECT COUNT(*) AS n FROM approval_event").fetchone()[
            "n"
        ]
        reviews = conn.execute(
            "SELECT COUNT(*) AS n FROM fix_branch_review WHERE fix_branch_id=?",
            (branch_id,),
        ).fetchone()["n"]
    return int(events), int(reviews)


def test_review_insert_failure_rolls_back_approval_event_and_status(
    approved_candidate,
):
    fix_branches, _repo, branch_id, _head, _validation_id = approved_candidate
    with dbutil.connect() as conn:
        conn.executescript(
            """
            CREATE TRIGGER injected_review_failure
              BEFORE INSERT ON fix_branch_review
              BEGIN SELECT RAISE(ABORT, 'injected review failure'); END;
            """
        )
        conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="injected review failure"):
        fix_branches.record_review(
            branch_id,
            reviewer="changeme",
            decision="approve",
            rationale="ship exact green head",
        )

    assert _approval_counts(branch_id) == (0, 0)
    branch = fix_branches.get_branch(branch_id)
    assert branch["status"] == "validated"
    assert fix_branches.current_validation(branch_id)["passed"] == 1


def test_ref_move_after_authorization_rolls_back_the_whole_approval(
    approved_candidate, monkeypatch
):
    from bin import approvals

    fix_branches, repo, branch_id, approved_head, _validation_id = approved_candidate

    _git(repo, "checkout", "fix/atomic-review")
    advanced_head = _commit(repo, "late.txt", "late change\n", "late advance")
    _git(repo, "checkout", "main")
    _git(repo, "update-ref", "refs/heads/fix/atomic-review", approved_head)

    real_record = approvals._record_event_in

    def record_then_move_ref(conn, **kwargs):
        event_id = real_record(conn, **kwargs)
        # A non-cooperating Git writer ignores our advisory lock.  The
        # approval transaction must therefore re-resolve before commit.
        _git(
            repo,
            "update-ref",
            "refs/heads/fix/atomic-review",
            advanced_head,
            approved_head,
        )
        return event_id

    monkeypatch.setattr(approvals, "_record_event_in", record_then_move_ref)

    with pytest.raises(ValueError, match="branch moved during approval"):
        fix_branches.record_review(
            branch_id,
            reviewer="changeme",
            decision="approve",
            rationale="ship exact green head",
        )

    assert _git(repo, "rev-parse", "refs/heads/fix/atomic-review") == advanced_head
    assert _approval_counts(branch_id) == (0, 0)
    branch = fix_branches.get_branch(branch_id)
    assert branch["status"] == "validated"
    assert branch["head_sha"] == approved_head
    assert fix_branches.current_validation(branch_id)["passed"] == 1


@pytest.fixture
def ranked_candidate(tmp_data_home, tmp_path):
    from bin import branch_validator, fix_branches

    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "fix/ranked")
    head = _commit(repo, "ranked.txt", "ranked fix\n", "fix: ranked candidate")
    _git(repo, "checkout", "main")
    fix_branches.init()
    _seed_workorder_ref(fix_branches, "ranked-item")
    _seed_pairs(fix_branches, "a" * 64, "b" * 64)
    branch_id = fix_branches.register_branch(
        str(repo), "fix/ranked", workorder_ref="ranked-item"
    )
    with dbutil.connect() as conn:
        branch_validator._ensure_schema(conn)
        conn.commit()
    standing = TournamentStanding(
        points=6,
        played=2,
        rank=1,
        rounds=3,
        pool_id="atomic-pool",
        pair_keys=["a" * 64, "b" * 64],
    )
    return fix_branches, branch_validator, branch_id, head, standing


def _validation_identity() -> tuple[str, str]:
    environment_json = json.dumps(
        {"commands": ["true"], "environment": {"runtime": "immutable"}},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(environment_json.encode()).hexdigest(), environment_json


def _project_evidence(branch_validator, branch_id, head, standing, outcome):
    evidence_ids = []

    def project(conn, validation):
        validation_id = (
            int(validation["id"])
            if isinstance(validation, (dict, sqlite3.Row))
            else int(validation)
        )
        evidence_ids.append(
            branch_validator._record_ranking_evidence_in(
                conn,
                branch_id,
                validation_id=validation_id,
                tested_sha=head,
                outcome=outcome,
                standing=standing,
                workorder_ref="ranked-item",
            )
        )

    return evidence_ids, project


def test_validation_and_ranking_evidence_rollback_as_one_unit(ranked_candidate):
    fix_branches, validator, branch_id, head, standing = ranked_candidate
    digest, environment_json = _validation_identity()
    _ids, project = _project_evidence(validator, branch_id, head, standing, "passed")

    def project_then_crash(conn, validation_id):
        project(conn, validation_id)
        raise KeyboardInterrupt("crash after ranking evidence")

    with pytest.raises(KeyboardInterrupt, match="after ranking evidence"):
        fix_branches.record_validation(
            branch_id,
            head,
            passed=True,
            green_cmd='["true"]',
            green_total=1,
            green_passed=1,
            environment_digest=digest,
            environment_json=environment_json,
            after_insert_locked=project_then_crash,
        )

    assert fix_branches.current_validation(branch_id) is None
    assert fix_branches.get_branch(branch_id)["status"] == "registered"
    assert validator.ranking_evidence_for_pool("atomic-pool") == []


def test_exact_validation_reuse_backfills_once_and_refuses_standing_drift(
    ranked_candidate,
):
    fix_branches, validator, branch_id, head, standing = ranked_candidate
    digest, environment_json = _validation_identity()
    validation_id = fix_branches.record_validation(
        branch_id,
        head,
        passed=True,
        green_cmd='["true"]',
        green_total=1,
        green_passed=1,
        environment_digest=digest,
        environment_json=environment_json,
    )

    first_ids, first_project = _project_evidence(
        validator, branch_id, head, standing, "passed"
    )
    reused = fix_branches.reuse_validation(
        branch_id,
        green_cmd='["true"]',
        environment_digest=digest,
        after_reuse_locked=first_project,
    )
    assert reused["id"] == validation_id
    assert len(first_ids) == 1

    second_ids, second_project = _project_evidence(
        validator, branch_id, head, standing, "passed"
    )
    fix_branches.reuse_validation(
        branch_id,
        green_cmd='["true"]',
        environment_digest=digest,
        after_reuse_locked=second_project,
    )
    assert second_ids == first_ids
    assert len(validator.ranking_evidence_for_pool("atomic-pool")) == 1

    drifted = TournamentStanding(**{**standing.model_dump(), "rank": 2, "points": 5})
    _drifted_ids, drifted_project = _project_evidence(
        validator, branch_id, head, drifted, "passed"
    )
    with pytest.raises(ValueError, match="different ranking evidence"):
        fix_branches.reuse_validation(
            branch_id,
            green_cmd='["true"]',
            environment_digest=digest,
            after_reuse_locked=drifted_project,
        )
    evidence = validator.ranking_evidence_for_pool("atomic-pool")
    assert len(evidence) == 1
    assert evidence[0]["standing"]["rank"] == 1


def _advanced_unpublished_head(repo, branch_name: str, old_head: str) -> str:
    _git(repo, "checkout", "--detach", old_head)
    advanced = _commit(repo, "late.txt", "late\n", "late raw ref move")
    _git(repo, "checkout", "main")
    assert _git(repo, "rev-parse", f"refs/heads/{branch_name}") == old_head
    return advanced


def test_raw_ref_move_rolls_back_validation_evidence_and_status(
    ranked_candidate,
):
    fix_branches, validator, branch_id, head, standing = ranked_candidate
    repo = Path(fix_branches.get_branch(branch_id)["repo_path"])
    digest, environment_json = _validation_identity()
    advanced = _advanced_unpublished_head(repo, "fix/ranked", head)
    _ids, project = _project_evidence(validator, branch_id, head, standing, "passed")

    def project_then_move(conn, validation_id):
        project(conn, validation_id)
        _git(
            repo,
            "update-ref",
            "refs/heads/fix/ranked",
            advanced,
            head,
        )

    with pytest.raises(ValueError, match="branch moved during validation"):
        fix_branches.record_validation(
            branch_id,
            head,
            passed=True,
            green_cmd='["true"]',
            green_total=1,
            green_passed=1,
            environment_digest=digest,
            environment_json=environment_json,
            after_insert_locked=project_then_move,
        )

    branch = fix_branches.get_branch(branch_id)
    assert branch["head_sha"] == head
    assert branch["status"] == "registered"
    assert branch["validations"] == []
    assert validator.ranking_evidence_for_pool("atomic-pool") == []


def test_raw_ref_move_rolls_back_reuse_evidence_and_status(
    ranked_candidate,
):
    fix_branches, validator, branch_id, head, standing = ranked_candidate
    repo = Path(fix_branches.get_branch(branch_id)["repo_path"])
    digest, environment_json = _validation_identity()
    validation_id = fix_branches.record_validation(
        branch_id,
        head,
        passed=True,
        green_cmd='["true"]',
        green_total=1,
        green_passed=1,
        environment_digest=digest,
        environment_json=environment_json,
    )
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE fix_branch SET status='registered' WHERE id=?", (branch_id,)
        )
        conn.commit()
    advanced = _advanced_unpublished_head(repo, "fix/ranked", head)
    _ids, project = _project_evidence(validator, branch_id, head, standing, "passed")

    def project_then_move(conn, validation):
        project(conn, validation)
        _git(
            repo,
            "update-ref",
            "refs/heads/fix/ranked",
            advanced,
            head,
        )

    with pytest.raises(ValueError, match="branch moved during validation reuse"):
        fix_branches.reuse_validation(
            branch_id,
            green_cmd='["true"]',
            environment_digest=digest,
            after_reuse_locked=project_then_move,
        )

    branch = fix_branches.get_branch(branch_id)
    assert branch["head_sha"] == head
    assert branch["status"] == "registered"
    assert [row["id"] for row in branch["validations"]] == [validation_id]
    assert validator.ranking_evidence_for_pool("atomic-pool") == []
