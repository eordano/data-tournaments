#!/usr/bin/env python3
"""Durable, least-privilege requests for fix-branch review and release.

The web process may authenticate a campaign collaborator and append a request, but it
must never need access to the worker-owned Git checkout or the release client.  Trusted
consumers claim these immutable requests separately and publish append-only outcomes.

This module deliberately starts with the authority boundary: request creation reads only
SQLite, resolves the branch's campaign from its finding, checks the caller's campaign
role, and binds the request to the exact registered head.  Execution lives behind the
claim API below, so adding consumers cannot turn UI-supplied repository or command values
into authority.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from typing import Any

from bin import campaign_loop, dbutil
from bin.operator_identity import (
    authoritative_actor as _authoritative_actor,
)
from bin.operator_identity import (
    identity_source as _identity_source,
)

MAX_RATIONALE_LENGTH = 4096
MAX_SOURCE_LENGTH = 512
MAX_EVENT_DETAIL_LENGTH = 4096
MAX_ATTEMPTS = 3
CLAIM_LEASE_SECONDS = 120

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
_REVIEW_DECISIONS = ("approve", "reject", "needs-changes")
_ACTIONS = ("review", "ship")
_TERMINAL_STATES = ("succeeded", "refused", "exhausted")

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS branch_control_request (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id     INTEGER NOT NULL REFERENCES campaign(id),
  fix_branch_id   INTEGER NOT NULL REFERENCES fix_branch(id),
  action          TEXT NOT NULL CHECK (action IN ('review','ship')),
  tested_sha      TEXT NOT NULL CHECK (
                    length(tested_sha)=40 AND tested_sha=lower(tested_sha)),
  decision        TEXT CHECK (decision IS NULL OR decision IN (
                    'approve','reject','needs-changes')),
  rationale       TEXT NOT NULL DEFAULT '' CHECK (length(rationale)<={MAX_RATIONALE_LENGTH}),
  requested_by    TEXT NOT NULL CHECK (
                    length(trim(requested_by)) BETWEEN 1 AND 256),
  identity_source TEXT NOT NULL CHECK (
                    length(trim(identity_source)) BETWEEN 1 AND 256),
  source          TEXT NOT NULL CHECK (length(trim(source)) BETWEEN 1 AND {MAX_SOURCE_LENGTH}),
  request_digest  TEXT NOT NULL UNIQUE CHECK (
                    length(request_digest)=64 AND request_digest=lower(request_digest)),
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  CHECK (
    (action='review' AND decision IS NOT NULL) OR
    (action='ship' AND decision IS NULL AND rationale='')
  )
);

CREATE INDEX IF NOT EXISTS idx_branch_control_request_campaign
  ON branch_control_request(campaign_id,id);
CREATE INDEX IF NOT EXISTS idx_branch_control_request_branch
  ON branch_control_request(fix_branch_id,id);

CREATE TRIGGER IF NOT EXISTS branch_control_request_exact_branch
  BEFORE INSERT ON branch_control_request
  WHEN NOT EXISTS (
    SELECT 1 FROM fix_branch branch
    JOIN finding finding ON finding.id=branch.finding_id
    WHERE branch.id=NEW.fix_branch_id
      AND finding.campaign_id=NEW.campaign_id
      AND branch.head_sha=NEW.tested_sha
  )
  BEGIN SELECT RAISE(ABORT, 'branch control request does not match its campaign branch head'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_request_immutable
  BEFORE UPDATE ON branch_control_request
  BEGIN SELECT RAISE(ABORT, 'branch control requests are immutable'); END;
CREATE TRIGGER IF NOT EXISTS branch_control_request_no_delete
  BEFORE DELETE ON branch_control_request
  BEGIN SELECT RAISE(ABORT, 'branch control requests are append-only'); END;

CREATE TABLE IF NOT EXISTS branch_control_attempt_event (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  request_id      INTEGER NOT NULL REFERENCES branch_control_request(id),
  attempt_no      INTEGER NOT NULL CHECK (attempt_no BETWEEN 1 AND {MAX_ATTEMPTS}),
  state           TEXT NOT NULL CHECK (state IN (
                    'claimed','succeeded','refused','failed','exhausted')),
  lease_token     TEXT NOT NULL CHECK (
                    length(lease_token)=32 AND lease_token=lower(lease_token)),
  lease_expires_at TEXT NOT NULL,
  worker_actor    TEXT NOT NULL CHECK (
                    length(trim(worker_actor)) BETWEEN 1 AND 256),
  identity_source TEXT NOT NULL CHECK (
                    length(trim(identity_source)) BETWEEN 1 AND 256),
  detail          TEXT NOT NULL DEFAULT '' CHECK (length(detail)<={MAX_EVENT_DETAIL_LENGTH}),
  review_id       INTEGER REFERENCES fix_branch_review(id),
  ship_id         INTEGER REFERENCES fix_branch_ship(id),
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  CHECK (
    (state='claimed' AND review_id IS NULL AND ship_id IS NULL) OR
    (state='succeeded' AND ((review_id IS NOT NULL) != (ship_id IS NOT NULL))) OR
    (state IN ('refused','failed','exhausted') AND review_id IS NULL AND ship_id IS NULL)
  ),
  UNIQUE(request_id,attempt_no,state)
);

CREATE INDEX IF NOT EXISTS idx_branch_control_event_request
  ON branch_control_attempt_event(request_id,id);

CREATE TRIGGER IF NOT EXISTS branch_control_claim_sequence
  BEFORE INSERT ON branch_control_attempt_event
  WHEN NEW.state='claimed' AND NEW.attempt_no != (
    SELECT COALESCE(MAX(attempt_no),0)+1 FROM branch_control_attempt_event
    WHERE request_id=NEW.request_id AND state='claimed'
  )
  BEGIN SELECT RAISE(ABORT, 'branch control claim attempt is out of sequence'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_one_live_claim
  BEFORE INSERT ON branch_control_attempt_event
  WHEN NEW.state='claimed' AND EXISTS (
    SELECT 1 FROM branch_control_attempt_event claimed
    WHERE claimed.request_id=NEW.request_id AND claimed.state='claimed'
      AND claimed.id=(
        SELECT MAX(latest.id) FROM branch_control_attempt_event latest
        WHERE latest.request_id=NEW.request_id
      )
      AND claimed.lease_expires_at>datetime('now')
  )
  BEGIN SELECT RAISE(ABORT, 'branch control request already has a live claim'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_terminal_matches_claim
  BEFORE INSERT ON branch_control_attempt_event
  WHEN NEW.state<>'claimed' AND (
    NOT EXISTS (
      SELECT 1 FROM branch_control_attempt_event claimed
      WHERE claimed.request_id=NEW.request_id
        AND claimed.attempt_no=NEW.attempt_no
        AND claimed.state='claimed'
        AND claimed.lease_token=NEW.lease_token
        AND claimed.lease_expires_at=NEW.lease_expires_at
        AND claimed.worker_actor=NEW.worker_actor
        AND claimed.identity_source=NEW.identity_source
    ) OR EXISTS (
      SELECT 1 FROM branch_control_attempt_event terminal
      WHERE terminal.request_id=NEW.request_id
        AND terminal.attempt_no=NEW.attempt_no
        AND terminal.state<>'claimed'
    )
  )
  BEGIN SELECT RAISE(ABORT, 'branch control result does not match its claim'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_success_exact_review
  BEFORE INSERT ON branch_control_attempt_event
  WHEN NEW.state='succeeded' AND NEW.review_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM branch_control_request request
    JOIN fix_branch_review review ON review.id=NEW.review_id
    WHERE request.id=NEW.request_id AND request.action='review'
      AND review.fix_branch_id=request.fix_branch_id
      AND review.tested_sha=request.tested_sha
      AND review.reviewer=request.requested_by
      AND review.decision=request.decision
      AND review.rationale=request.rationale
  )
  BEGIN SELECT RAISE(ABORT, 'branch control result does not match its review'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_success_exact_ship
  BEFORE INSERT ON branch_control_attempt_event
  WHEN NEW.state='succeeded' AND NEW.ship_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM branch_control_request request
    JOIN fix_branch_ship ship ON ship.id=NEW.ship_id
    WHERE request.id=NEW.request_id AND request.action='ship'
      AND ship.fix_branch_id=request.fix_branch_id
      AND ship.tested_sha=request.tested_sha
      AND ship.requested_by=request.requested_by
  )
  BEGIN SELECT RAISE(ABORT, 'branch control result does not match its ship'); END;

CREATE TRIGGER IF NOT EXISTS branch_control_event_immutable
  BEFORE UPDATE ON branch_control_attempt_event
  BEGIN SELECT RAISE(ABORT, 'branch control attempt events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS branch_control_event_no_delete
  BEFORE DELETE ON branch_control_attempt_event
  BEGIN SELECT RAISE(ABORT, 'branch control attempt events are append-only'); END;
"""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _bounded(value: object, *, label: str, maximum: int, required: bool = True) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{label} is required")
    if "\x00" in text or len(text) > maximum:
        raise ValueError(f"{label} must be at most {maximum} characters without NUL")
    return text


def init() -> None:
    campaign_loop.init()
    with dbutil.connect() as conn:
        conn.executescript(_SCHEMA)
        conn.commit()


def _branch_context(conn: sqlite3.Connection, fix_branch_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT branch.*,finding.campaign_id,campaign.name AS campaign_name "
        "FROM fix_branch branch "
        "JOIN finding finding ON finding.id=branch.finding_id "
        "JOIN campaign campaign ON campaign.id=finding.campaign_id "
        "JOIN campaign_domain_link link ON link.campaign_id=campaign.id "
        "WHERE branch.id=?",
        (fix_branch_id,),
    ).fetchone()
    if row is None:
        raise LookupError(
            f"fix_branch {fix_branch_id} is not linked to an automated campaign"
        )
    if not _SHA_RE.fullmatch(str(row["head_sha"])):
        raise ValueError("fix branch head is not an exact lowercase commit SHA")
    return row


def _request(
    fix_branch_id: int,
    *,
    action: str,
    decision: str | None,
    rationale: str,
    actor: str | None,
    source: str,
) -> dict[str, Any]:
    if action not in _ACTIONS:
        raise ValueError(f"action must be one of {_ACTIONS}")
    principal = _authoritative_actor(actor, action=f"branch {action} request")
    identity_source = _identity_source()
    source = _bounded(source, label="branch control source", maximum=MAX_SOURCE_LENGTH)
    rationale = _bounded(
        rationale,
        label="review rationale",
        maximum=MAX_RATIONALE_LENGTH,
        required=False,
    )
    if action == "review":
        if decision not in _REVIEW_DECISIONS:
            raise ValueError(f"decision must be one of {_REVIEW_DECISIONS}")
    elif decision is not None or rationale:
        raise ValueError("ship requests cannot carry a review decision or rationale")

    init()
    with dbutil.connect(immediate=True) as conn:
        branch = _branch_context(conn, fix_branch_id)
        roles = ("owner", "editor", "reviewer") if action == "review" else ("owner",)
        campaign_loop._require_role(
            conn,
            int(branch["campaign_id"]),
            principal,
            roles,
            (
                "campaign review requires an owner, editor, or reviewer"
                if action == "review"
                else "campaign release requires the campaign owner"
            ),
        )
        expected_status = "validated" if action == "review" else "approved"
        if branch["status"] != expected_status:
            raise ValueError(
                f"branch {action} request requires status {expected_status}, "
                f"not {branch['status']}"
            )
        if action == "review" and decision == "approve":
            validation = conn.execute(
                "SELECT passed FROM fix_branch_validation "
                "WHERE fix_branch_id=? AND tested_sha=? ORDER BY id DESC LIMIT 1",
                (fix_branch_id, branch["head_sha"]),
            ).fetchone()
            if validation is None or int(validation["passed"]) != 1:
                raise ValueError(
                    "approval request requires a passing current validation"
                )

        bound = {
            "version": 1,
            "campaign_id": int(branch["campaign_id"]),
            "fix_branch_id": int(fix_branch_id),
            "action": action,
            "tested_sha": str(branch["head_sha"]),
            "decision": decision,
            "rationale": rationale,
            "requested_by": principal,
            "identity_source": identity_source,
            "source": source,
        }
        request_digest = _digest(bound)
        prior = conn.execute(
            "SELECT * FROM branch_control_request WHERE request_digest=?",
            (request_digest,),
        ).fetchone()
        if prior is not None:
            conn.commit()
            return {**dict(prior), "reused": True}

        cur = conn.execute(
            "INSERT INTO branch_control_request("
            "campaign_id,fix_branch_id,action,tested_sha,decision,rationale,"
            "requested_by,identity_source,source,request_digest) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                bound["campaign_id"],
                bound["fix_branch_id"],
                action,
                bound["tested_sha"],
                decision,
                rationale,
                principal,
                identity_source,
                source,
                request_digest,
            ),
        )
        request_id = int(cur.lastrowid)
        provenance = campaign_loop._provenance(
            {
                "source": source,
                "branch_control_request_id": request_id,
                "request_digest": request_digest,
            },
            actor=principal,
        )
        campaign_loop._insert_activity(
            conn,
            int(branch["campaign_id"]),
            None,
            principal,
            f"branch_{action}_requested",
            {
                "request_id": request_id,
                "fix_branch_id": int(fix_branch_id),
                "tested_sha": bound["tested_sha"],
                "decision": decision,
            },
            provenance,
        )
        conn.commit()
        return {
            "id": request_id,
            **bound,
            "request_digest": request_digest,
            "reused": False,
        }


def request_review(
    fix_branch_id: int,
    *,
    decision: str,
    rationale: str = "",
    actor: str | None = None,
    source: str = "branch-control-cli",
) -> dict[str, Any]:
    return _request(
        fix_branch_id,
        action="review",
        decision=decision,
        rationale=rationale,
        actor=actor,
        source=source,
    )


def request_ship(
    fix_branch_id: int,
    *,
    actor: str | None = None,
    source: str = "branch-control-cli",
) -> dict[str, Any]:
    return _request(
        fix_branch_id,
        action="ship",
        decision=None,
        rationale="",
        actor=actor,
        source=source,
    )


def claim_next(
    action: str,
    *,
    actor: str | None = None,
    lease_seconds: int = CLAIM_LEASE_SECONDS,
) -> dict[str, Any] | None:
    """Claim one pending request; an expired claim is retried as the same request."""
    if action not in _ACTIONS:
        raise ValueError(f"action must be one of {_ACTIONS}")
    if not 1 <= int(lease_seconds) <= 3600:
        raise ValueError("branch control lease must be between 1 and 3600 seconds")
    worker = _authoritative_actor(actor, action=f"branch {action} consumer")
    identity_source = _identity_source()
    init()
    with dbutil.connect(immediate=True) as conn:
        request = conn.execute(
            "SELECT request.* FROM branch_control_request request "
            "WHERE request.action=? "
            "AND NOT EXISTS (SELECT 1 FROM branch_control_attempt_event terminal "
            " WHERE terminal.request_id=request.id "
            " AND terminal.state IN ('succeeded','refused','exhausted')) "
            "AND ("
            " NOT EXISTS (SELECT 1 FROM branch_control_attempt_event any_event "
            "             WHERE any_event.request_id=request.id) "
            " OR EXISTS (SELECT 1 FROM branch_control_attempt_event latest "
            "            WHERE latest.request_id=request.id "
            "              AND latest.id=(SELECT MAX(candidate.id) "
            "                             FROM branch_control_attempt_event candidate "
            "                             WHERE candidate.request_id=request.id) "
            "              AND (latest.state='failed' OR "
            "                   (latest.state='claimed' "
            "                    AND latest.lease_expires_at<=datetime('now'))))"
            ") ORDER BY request.id LIMIT 1",
            (action,),
        ).fetchone()
        if request is None:
            conn.commit()
            return None
        attempt_no = int(
            conn.execute(
                "SELECT COALESCE(MAX(attempt_no),0)+1 AS attempt_no "
                "FROM branch_control_attempt_event "
                "WHERE request_id=? AND state='claimed'",
                (request["id"],),
            ).fetchone()["attempt_no"]
        )
        if attempt_no > MAX_ATTEMPTS:
            raise RuntimeError("branch control retry budget was not closed terminally")
        token = uuid.uuid4().hex
        assert _TOKEN_RE.fullmatch(token)
        lease_expires_at = conn.execute(
            "SELECT datetime('now', ?) AS expires",
            (f"+{int(lease_seconds)} seconds",),
        ).fetchone()["expires"]
        cur = conn.execute(
            "INSERT INTO branch_control_attempt_event("
            "request_id,attempt_no,state,lease_token,lease_expires_at,"
            "worker_actor,identity_source,detail) "
            "VALUES (?,?,'claimed',?,?,?,?,?)",
            (
                request["id"],
                attempt_no,
                token,
                lease_expires_at,
                worker,
                identity_source,
                "recovered expired claim" if attempt_no > 1 else "initial claim",
            ),
        )
        conn.commit()
        return {
            "event_id": int(cur.lastrowid),
            "request": dict(request),
            "attempt_no": attempt_no,
            "lease_token": token,
            "lease_expires_at": lease_expires_at,
            "worker_actor": worker,
            "identity_source": identity_source,
        }


def finish_claim(
    claim: dict[str, Any],
    *,
    state: str,
    detail: str = "",
    review_id: int | None = None,
    ship_id: int | None = None,
) -> int:
    """Append one exact terminal result for the latest claim."""
    if state not in ("succeeded", "refused", "failed", "exhausted"):
        raise ValueError("branch control result state is invalid")
    if state == "failed" and int(claim["attempt_no"]) >= MAX_ATTEMPTS:
        state = "exhausted"
    detail = _bounded(
        detail,
        label="branch control result detail",
        maximum=MAX_EVENT_DETAIL_LENGTH,
        required=False,
    )
    request = claim["request"]
    init()
    with dbutil.connect(immediate=True) as conn:
        latest = conn.execute(
            "SELECT * FROM branch_control_attempt_event "
            "WHERE request_id=? ORDER BY id DESC LIMIT 1",
            (request["id"],),
        ).fetchone()
        if (
            latest is None
            or latest["state"] != "claimed"
            or int(latest["attempt_no"]) != int(claim["attempt_no"])
            or latest["lease_token"] != claim["lease_token"]
        ):
            raise RuntimeError("branch control claim is no longer current")
        cur = conn.execute(
            "INSERT INTO branch_control_attempt_event("
            "request_id,attempt_no,state,lease_token,lease_expires_at,worker_actor,"
            "identity_source,detail,review_id,ship_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                request["id"],
                claim["attempt_no"],
                state,
                claim["lease_token"],
                claim["lease_expires_at"],
                claim["worker_actor"],
                claim["identity_source"],
                detail,
                review_id,
                ship_id,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def request_projection(fix_branch_id: int) -> list[dict[str, Any]]:
    """Return requests with their latest append-only execution event."""
    init()
    with dbutil.connect(readonly=True) as conn:
        rows = conn.execute(
            "SELECT request.*,event.id AS event_id,event.attempt_no,event.state,"
            "event.detail,event.review_id,event.ship_id,event.created_at AS event_created_at "
            "FROM branch_control_request request "
            "LEFT JOIN branch_control_attempt_event event ON event.id=("
            " SELECT MAX(latest.id) FROM branch_control_attempt_event latest "
            " WHERE latest.request_id=request.id) "
            "WHERE request.fix_branch_id=? ORDER BY request.id",
            (fix_branch_id,),
        ).fetchall()
        return [dict(row) for row in rows]
