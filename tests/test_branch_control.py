"""Least-privilege, append-only branch review/release request ledger."""

from __future__ import annotations

import sqlite3

import pytest

from bin import branch_control, dbutil

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture
def control_home(tmp_data_home, monkeypatch):
    monkeypatch.setenv("DT_OPERATOR", "owner")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "pytest:campaign-session")
    branch_control.init()
    with dbutil.connect() as conn:
        project_id = conn.execute(
            "INSERT INTO project(name) VALUES ('js-sdk-toolchain')"
        ).lastrowid
        domain_id = conn.execute(
            "INSERT INTO domain(name,generator_prompt,judge_prompt,corpus_source) "
            "VALUES ('js-sdk-improvements','','','{}')"
        ).lastrowid
        campaign_id = conn.execute(
            "INSERT INTO campaign(project_id,name,kind) "
            "VALUES (?,'js-sdk-campaign','bugsweep')",
            (project_id,),
        ).lastrowid
        conn.execute(
            "INSERT INTO campaign_domain_link("
            "campaign_id,domain_id,created_by,identity_source,source) "
            "VALUES (?,?,'owner','pytest','pytest')",
            (campaign_id, domain_id),
        )
        for actor, role in (
            ("owner", "owner"),
            ("editor", "editor"),
            ("reviewer", "reviewer"),
            ("viewer", "viewer"),
        ):
            conn.execute(
                "INSERT INTO campaign_loop_member("
                "campaign_id,user_id,role,notifications) VALUES (?,?,?,1)",
                (campaign_id, actor, role),
            )
        finding_id = conn.execute(
            "INSERT INTO finding(campaign_id,slug,title) "
            "VALUES (?,'rank-1','Rank one')",
            (campaign_id,),
        ).lastrowid
        branch_id = conn.execute(
            "INSERT INTO fix_branch("
            "finding_id,repo_path,branch_name,base_sha,head_sha,status) "
            "VALUES (?,'/worker/repo','fix/rank-1',?,?,'validated')",
            (finding_id, BASE, HEAD),
        ).lastrowid
        validation_id = conn.execute(
            "INSERT INTO fix_branch_validation("
            "fix_branch_id,tested_sha,green_total,green_passed,guard_total,guard_passed,passed) "
            "VALUES (?,?,1,1,1,1,1)",
            (branch_id, HEAD),
        ).lastrowid
        conn.commit()
    return {
        "home": tmp_data_home,
        "campaign_id": int(campaign_id),
        "branch_id": int(branch_id),
        "validation_id": int(validation_id),
    }


def _actor(monkeypatch, actor: str, source: str = "pytest:campaign-session") -> None:
    monkeypatch.setenv("DT_OPERATOR", actor)
    monkeypatch.setenv("DT_IDENTITY_SOURCE", source)


def _request_review(control_home, **kwargs):
    return branch_control.request_review(
        control_home["branch_id"],
        decision="approve",
        rationale="current validation is complete",
        actor=kwargs.pop("actor", None),
        source=kwargs.pop("source", "ui:/branch-fixes/1"),
        **kwargs,
    )


def _raw(home):
    conn = sqlite3.connect(home / "judgements.db")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def test_review_request_is_exact_idempotent_and_notifies_members(
    control_home, monkeypatch
):
    first = _request_review(control_home, actor="owner")
    second = _request_review(control_home, actor="owner")

    assert first["reused"] is False
    assert second["reused"] is True
    assert second["id"] == first["id"]
    assert first["tested_sha"] == HEAD
    assert first["identity_source"] == "pytest:campaign-session"

    with _raw(control_home["home"]) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM branch_control_request").fetchone()[0]
            == 1
        )
        activity = conn.execute(
            "SELECT event_type,actor,detail_json FROM campaign_loop_activity"
        ).fetchone()
        assert activity["event_type"] == "branch_review_requested"
        assert activity["actor"] == "owner"
        # The owner does not notify themself; every other subscribed collaborator does.
        assert (
            conn.execute("SELECT COUNT(*) FROM campaign_loop_notification").fetchone()[
                0
            ]
            == 3
        )


@pytest.mark.parametrize("actor", ["owner", "editor", "reviewer"])
def test_review_roles_are_authorized(control_home, monkeypatch, actor):
    _actor(monkeypatch, actor)
    result = branch_control.request_review(
        control_home["branch_id"],
        decision="needs-changes",
        rationale=f"requested by {actor}",
        actor=actor,
        source="ui:/branch-fixes/1",
    )
    assert result["requested_by"] == actor


def test_viewer_cannot_review_and_only_owner_can_ship(control_home, monkeypatch):
    _actor(monkeypatch, "viewer")
    with pytest.raises(ValueError, match="owner, editor, or reviewer"):
        branch_control.request_review(
            control_home["branch_id"],
            decision="reject",
            actor="viewer",
        )

    with _raw(control_home["home"]) as conn:
        conn.execute(
            "UPDATE fix_branch SET status='approved' WHERE id=?",
            (control_home["branch_id"],),
        )
        conn.commit()

    _actor(monkeypatch, "editor")
    with pytest.raises(ValueError, match="campaign owner"):
        branch_control.request_ship(control_home["branch_id"], actor="editor")

    _actor(monkeypatch, "owner")
    result = branch_control.request_ship(control_home["branch_id"], actor="owner")
    assert result["action"] == "ship"
    assert result["decision"] is None


def test_identity_refuses_before_branch_lookup(control_home, monkeypatch):
    _actor(monkeypatch, "owner")
    with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
        branch_control.request_review(
            999_999,
            decision="reject",
            actor="forged",
        )

    monkeypatch.delenv("DT_OPERATOR")
    with pytest.raises(ValueError, match="requires DT_OPERATOR"):
        branch_control.request_ship(999_999, actor="owner")


def test_approval_request_requires_current_green_validation(control_home):
    with _raw(control_home["home"]) as conn:
        conn.execute(
            "INSERT INTO fix_branch_validation("
            "fix_branch_id,tested_sha,green_total,green_passed,guard_total,guard_passed,passed) "
            "VALUES (?,?,1,0,1,0,0)",
            (control_home["branch_id"], HEAD),
        )
        conn.commit()
    with pytest.raises(ValueError, match="passing current validation"):
        _request_review(control_home, actor="owner")


def test_request_rows_are_database_bound_and_append_only(control_home):
    request = _request_review(control_home, actor="owner")
    with _raw(control_home["home"]) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="campaign branch head"):
            conn.execute(
                "INSERT INTO branch_control_request("
                "campaign_id,fix_branch_id,action,tested_sha,decision,rationale,"
                "requested_by,identity_source,source,request_digest) "
                "SELECT campaign_id,fix_branch_id,action,?,decision,rationale,"
                "requested_by,identity_source,source,? "
                "FROM branch_control_request WHERE id=?",
                ("c" * 40, "d" * 64, request["id"]),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE branch_control_request SET source='tampered' WHERE id=?",
                (request["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "DELETE FROM branch_control_request WHERE id=?", (request["id"],)
            )


def test_live_claim_is_exclusive_and_exact_success_is_database_bound(
    control_home, monkeypatch
):
    request = _request_review(control_home, actor="owner")
    _actor(monkeypatch, "worker", "systemd:branch-review-consumer")
    claim = branch_control.claim_next("review", actor="worker")
    assert claim is not None
    assert claim["request"]["id"] == request["id"]
    assert branch_control.claim_next("review", actor="worker") is None

    with _raw(control_home["home"]) as conn:
        review_id = conn.execute(
            "INSERT INTO fix_branch_review("
            "fix_branch_id,tested_sha,reviewer,decision,rationale) "
            "VALUES (?,?,?,?,?)",
            (
                control_home["branch_id"],
                HEAD,
                "owner",
                "approve",
                "current validation is complete",
            ),
        ).lastrowid
        conn.commit()

    event_id = branch_control.finish_claim(
        claim,
        state="succeeded",
        review_id=int(review_id),
        detail="review committed",
    )
    assert event_id > claim["event_id"]
    assert branch_control.claim_next("review", actor="worker") is None
    projection = branch_control.request_projection(control_home["branch_id"])
    assert projection[0]["state"] == "succeeded"
    assert projection[0]["review_id"] == review_id

    with _raw(control_home["home"]) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="does not match its review"):
            # A different review cannot be attached to another exact request.
            wrong = conn.execute(
                "INSERT INTO fix_branch_review("
                "fix_branch_id,tested_sha,reviewer,decision,rationale) "
                "VALUES (?,?,?,?,?)",
                (
                    control_home["branch_id"],
                    HEAD,
                    "owner",
                    "reject",
                    "different",
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO branch_control_attempt_event("
                "request_id,attempt_no,state,lease_token,lease_expires_at,"
                "worker_actor,identity_source,review_id) VALUES (?,?,?,?,?,?,?,?)",
                (
                    request["id"],
                    claim["attempt_no"],
                    "succeeded",
                    claim["lease_token"],
                    claim["lease_expires_at"],
                    claim["worker_actor"],
                    claim["identity_source"],
                    wrong,
                ),
            )


def test_failed_claims_retry_boundedly_then_exhaust(control_home, monkeypatch):
    _request_review(control_home, actor="owner")
    _actor(monkeypatch, "worker", "systemd:branch-review-consumer")

    states = []
    for expected_attempt in range(1, branch_control.MAX_ATTEMPTS + 1):
        claim = branch_control.claim_next("review", actor="worker")
        assert claim is not None
        assert claim["attempt_no"] == expected_attempt
        branch_control.finish_claim(claim, state="failed", detail="temporary failure")
        states.append(
            branch_control.request_projection(control_home["branch_id"])[0]["state"]
        )

    assert states == ["failed", "failed", "exhausted"]
    assert branch_control.claim_next("review", actor="worker") is None


def test_expired_claim_re_adopts_same_request(control_home, monkeypatch):
    request = _request_review(control_home, actor="owner")
    _actor(monkeypatch, "worker", "systemd:branch-review-consumer")
    with _raw(control_home["home"]) as conn:
        conn.execute(
            "INSERT INTO branch_control_attempt_event("
            "request_id,attempt_no,state,lease_token,lease_expires_at,worker_actor,"
            "identity_source,detail) VALUES (?,1,'claimed',?,'2000-01-01 00:00:00',"
            "'dead-worker','systemd:old','initial claim')",
            (request["id"], "1" * 32),
        )
        conn.commit()

    recovered = branch_control.claim_next("review", actor="worker")
    assert recovered is not None
    assert recovered["request"]["id"] == request["id"]
    assert recovered["attempt_no"] == 2
    with _raw(control_home["home"]) as conn:
        detail = conn.execute(
            "SELECT detail FROM branch_control_attempt_event WHERE id=?",
            (recovered["event_id"],),
        ).fetchone()["detail"]
    assert detail == "recovered expired claim"


def test_event_rows_are_append_only(control_home, monkeypatch):
    _request_review(control_home, actor="owner")
    _actor(monkeypatch, "worker", "systemd:branch-review-consumer")
    claim = branch_control.claim_next("review", actor="worker")
    assert claim is not None
    with _raw(control_home["home"]) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE branch_control_attempt_event SET detail='tampered' WHERE id=?",
                (claim["event_id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "DELETE FROM branch_control_attempt_event WHERE id=?",
                (claim["event_id"],),
            )
