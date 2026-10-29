#!/usr/bin/env python3
"""Durable, steerable execution loop for ranked campaign work orders.

SQLite state machine: agents and UI call small transitions; gates, evaluations,
assignments, comments and approvals are append-only with explicit provenance, lane rows
are the current projection. ``replay`` seeds REPRESENTATIVE (not forensic) data for the
4 September Unity Explorer ten-lane run; unknown names, commits and timings stay
unavailable.
"""
from __future__ import annotations

import argparse
import contextvars
import hashlib
import json
import re
import secrets
import sqlite3
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin.cliutil import subcommands
from bin.operator_identity import (
    authoritative_actor as _resolve_authoritative_actor,
    identity_source as _identity_source,
)
from bin.workorder import (
    RepoSnapshot,
    TournamentStanding,
    WorkOrder,
    WorkOrderDraft,
    finalize_work_order,
    to_lane_contract,
)

LANE_STATUSES = (
    "queued", "working", "gating", "review", "repair",
    "ready_for_union", "exhausted", "excluded", "shipped",
)
GATE_KINDS = ("deterministic", "llm")
VERDICTS = ("PASS", "FAIL")
EVALUATION_ROLES = ("reviewer", "synthesis")
MEMBER_ROLES = ("owner", "editor", "reviewer", "viewer")
PRESENCE_STATES = ("active", "away", "offline")
MENTION_RE = re.compile(r"(?<![\w.-])@([A-Za-z0-9][\w.-]*)")
_REPRESENTATIVE_SEEDING = contextvars.ContextVar(
    "campaign_loop_representative_seeding", default=False
)

def init() -> None:
    from bin import approvals, catalog

    catalog.init()
    approvals.init()

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()

def _authoritative_actor(claimed: str | None, *, action: str) -> str:
    """Keep the fixture-only replay bypass outside the production resolver."""
    claimed_actor = str(claimed or "").strip()
    if _REPRESENTATIVE_SEEDING.get():
        if not claimed_actor:
            raise ValueError(f"{action} requires an explicit replay actor")
        if "\x00" in claimed_actor or len(claimed_actor) > 256:
            raise ValueError(
                f"{action} replay actor must be a bounded string without NUL"
            )
        return claimed_actor
    return _resolve_authoritative_actor(claimed_actor, action=action)

def _provenance(value: dict[str, Any], *, actor: str = "") -> str:
    if not isinstance(value, dict) or not value:
        raise ValueError("provenance must be a non-empty object")
    out = dict(value)
    if actor:
        out["actor"] = actor
        out["identity_source"] = (
            "representative_replay_fixture"
            if _REPRESENTATIVE_SEEDING.get()
            else _identity_source()
        )
    if not str(out.get("actor", "")).strip():
        raise ValueError("provenance.actor is required")
    if not str(out.get("source", "")).strip():
        raise ValueError("provenance.source is required")
    return _canonical(out)

def _principal(actor: str | None, provenance: dict[str, Any], *, action: str) -> tuple[str, str]:
    actor = _authoritative_actor(actor, action=action)
    return actor, _provenance(provenance, actor=actor)

def _as_dict(row: sqlite3.Row, json_fields: Iterable[str] = ()) -> dict[str, Any]:
    out = dict(row)
    for field in json_fields:
        if out.get(field) is not None:
            out[field] = json.loads(out[field])
    return out

def _campaign(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM campaign WHERE name=?", (name,)).fetchone()
    if row is None:
        raise LookupError(f"no campaign named {name!r}")
    return row

def _lane(conn: sqlite3.Connection, campaign: str, lane_key: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT l.* FROM campaign_loop_lane l JOIN campaign c ON c.id=l.campaign_id "
        "WHERE c.name=? AND l.lane_key=?",
        (campaign, lane_key),
    ).fetchone()
    if row is None:
        raise LookupError(f"no lane {lane_key!r} in campaign {campaign!r}")
    return row

def _latest_work_order(conn: sqlite3.Connection, lane_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM campaign_loop_work_order WHERE lane_id=? "
        "ORDER BY revision DESC LIMIT 1",
        (lane_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"lane {lane_id} has no work order")
    return row

def _insert_activity(
    conn: sqlite3.Connection, campaign_id: int, lane_id: int | None, actor: str,
    event_type: str, detail: dict[str, Any], provenance_json: str,
    extra_recipients: Iterable[str] = (),
) -> int:
    cur = conn.execute(
        "INSERT INTO campaign_loop_activity"
        "(campaign_id,lane_id,actor,event_type,detail_json,provenance_json) "
        "VALUES (?,?,?,?,?,?)",
        (campaign_id, lane_id, actor, event_type, _canonical(detail), provenance_json),
    )
    activity_id = cur.lastrowid
    extra = set(extra_recipients)
    recipients = {
        str(r["user_id"])
        for r in conn.execute(
            "SELECT user_id FROM campaign_loop_member "
            "WHERE campaign_id=? AND notifications=1 AND user_id<>?",
            (campaign_id, actor),
        ).fetchall()
    }
    recipients.update(str(r) for r in extra if str(r) != actor)
    for recipient in sorted(recipients):
        conn.execute(
            "INSERT INTO campaign_loop_notification"
            "(campaign_id,recipient,activity_id,kind) VALUES (?,?,?,?)",
            (campaign_id, recipient, activity_id,
             "mention" if recipient in extra else "activity"),
        )
    return activity_id

def _member_role(
    conn: sqlite3.Connection, campaign_id: int, user_id: str
) -> str | None:
    row = conn.execute(
        "SELECT role FROM campaign_loop_member WHERE campaign_id=? AND user_id=?",
        (campaign_id, user_id),
    ).fetchone()
    return str(row["role"]) if row is not None else None

def _require_role(
    conn: sqlite3.Connection, campaign_id: int, user_id: str, roles: tuple[str, ...], error: str
) -> None:
    if _member_role(conn, campaign_id, user_id) not in roles:
        raise ValueError(error)

def _set_lane_status(conn: sqlite3.Connection, lane_id: int, status: str) -> None:
    conn.execute(
        "UPDATE campaign_loop_lane SET status=?,updated_at=datetime('now') WHERE id=?",
        (status, lane_id),
    )

def _verdicts(conn: sqlite3.Connection, sql: str, *params: Any) -> dict[int, str]:
    return {r["ordinal"]: r["verdict"] for r in conn.execute(sql, params).fetchall()}

def _gate_results(conn: sqlite3.Connection, lane: sqlite3.Row, work: sqlite3.Row) -> dict[int, str]:
    return _verdicts(
        conn, "SELECT ordinal,verdict FROM campaign_loop_gate_run WHERE lane_id=? AND work_order_id=?",
        lane["id"], work["id"],
    )

def _required_pass(
    conn: sqlite3.Connection, table: str, campaign_id: int, results: dict[int, str],
    gate_kind: str | None = None,
) -> bool:
    specs = conn.execute(
        f"SELECT ordinal FROM {table} WHERE campaign_id=? AND required=1"
        + (" AND gate_kind=?" if gate_kind else ""),
        (campaign_id, *([gate_kind] if gate_kind else [])),
    ).fetchall()
    return bool(specs) and all(results.get(s["ordinal"]) == "PASS" for s in specs)

def _blocked_predecessors(
    conn: sqlite3.Connection, table: str, campaign_id: int, ordinal: int, results: dict[int, str]
) -> list[str]:
    return [
        r["name"]
        for r in conn.execute(
            f"SELECT name,ordinal FROM {table} WHERE campaign_id=? AND required=1 "
            "AND ordinal<? ORDER BY ordinal",
            (campaign_id, ordinal),
        ).fetchall()
        if results.get(r["ordinal"]) != "PASS"
    ]

def _reviewer_count(conn: sqlite3.Connection, lane: sqlite3.Row, work: sqlite3.Row) -> int:
    return conn.execute(
        "SELECT COUNT(DISTINCT reviewer) FROM campaign_loop_evaluation "
        "WHERE lane_id=? AND work_order_id=? AND role='reviewer'",
        (lane["id"], work["id"]),
    ).fetchone()[0]

def _latest_synthesis(
    conn: sqlite3.Connection, lane: sqlite3.Row, work: sqlite3.Row
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT verdict FROM campaign_loop_evaluation WHERE lane_id=? "
        "AND work_order_id=? AND role='synthesis' ORDER BY id DESC LIMIT 1",
        (lane["id"], work["id"]),
    ).fetchone()

def _repair_or_exhausted(lane: sqlite3.Row) -> str:
    return "exhausted" if lane["current_round"] >= lane["max_review_rounds"] else "repair"

def _union(
    conn: sqlite3.Connection, campaign_id: int, union_id: int, *, status: str, error: str
) -> sqlite3.Row:
    union = conn.execute(
        "SELECT * FROM campaign_loop_union WHERE id=? AND campaign_id=?",
        (union_id, campaign_id),
    ).fetchone()
    if union is None or union["status"] != status:
        raise ValueError(error)
    return union

def add_member(
    campaign: str,
    user_id: str,
    *,
    role: str,
    notifications: bool = True,
    actor: str | None = None,
) -> None:
    if role not in MEMBER_ROLES:
        raise ValueError(f"role must be one of {MEMBER_ROLES}")
    if not user_id.strip():
        raise ValueError("user_id must be non-empty")
    principal = _authoritative_actor(actor, action="member change")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        member_count = conn.execute(
            "SELECT COUNT(*) FROM campaign_loop_member WHERE campaign_id=?", (camp["id"],)
        ).fetchone()[0]
        if not _REPRESENTATIVE_SEEDING.get():
            if member_count == 0:
                if user_id != principal or role != "owner":
                    raise ValueError(
                        "the first campaign member must add themself as owner"
                    )
            elif _member_role(conn, camp["id"], principal) != "owner":
                raise ValueError("only a campaign owner can change membership")
        conn.execute(
            "INSERT INTO campaign_loop_member(campaign_id,user_id,role,notifications) "
            "VALUES (?,?,?,?) ON CONFLICT(campaign_id,user_id) DO UPDATE SET "
            "role=excluded.role, notifications=excluded.notifications",
            (camp["id"], user_id, role, int(notifications)),
        )
        conn.commit()

def create_invite(
    campaign: str,
    user_id: str,
    *,
    role: str,
    actor: str,
    provenance: dict[str, Any],
    expires_hours: int = 168,
) -> dict[str, Any]:
    """Issue a campaign bearer credential once; only its SHA-256 is stored. Redeeming it
    establishes the browser session that supplies ``DT_OPERATOR``."""
    if role not in MEMBER_ROLES:
        raise ValueError(f"role must be one of {MEMBER_ROLES}")
    user_id = user_id.strip()
    if not user_id:
        raise ValueError("user_id must be non-empty")
    if expires_hours < 1 or expires_hours > 24 * 30:
        raise ValueError("invite expiry must be between 1 hour and 30 days")
    principal, provenance_json = _principal(actor, provenance, action="campaign invitation")
    token = secrets.token_urlsafe(32)
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        _require_role(conn, camp["id"], principal, ("owner",),
                      "only a campaign owner can invite collaborators")
        existing_role = _member_role(conn, camp["id"], user_id)
        if existing_role is None:
            conn.execute(
                "INSERT INTO campaign_loop_member"
                "(campaign_id,user_id,role,notifications) VALUES (?,?,?,1)",
                (camp["id"], user_id, role),
            )
        elif existing_role != role:
            raise ValueError(
                f"member {user_id!r} already has role {existing_role!r}; change membership first"
            )
        cur = conn.execute(
            "INSERT INTO campaign_loop_invite"
            "(campaign_id,user_id,role,token_digest,expires_at,created_by,provenance_json) "
            "VALUES (?,?,?,?,datetime('now', ?),?,?)",
            (
                camp["id"], user_id, role, token_digest,
                f"+{expires_hours} hours", principal, provenance_json,
            ),
        )
        _insert_activity(
            conn, camp["id"], None, principal, "collaborator_invited",
            {"user": user_id, "role": role, "invite_id": cur.lastrowid}, provenance_json,
            (user_id,),
        )
        conn.commit()
    return {
        "token": token,
        "user_id": user_id,
        "role": role,
        "expires_hours": expires_hours,
    }

def redeem_invite(campaign: str, token: str) -> dict[str, Any]:
    """Resolve a valid campaign credential without accepting a claimed actor."""
    token = token.strip()
    if not token:
        raise ValueError("campaign access code is required")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with dbutil.connect() as conn:
        camp = _campaign(conn, campaign)
        row = conn.execute(
            "SELECT i.user_id,i.role,i.expires_at,m.role AS current_role "
            "FROM campaign_loop_invite i "
            "JOIN campaign_loop_member m ON m.campaign_id=i.campaign_id "
            "AND m.user_id=i.user_id "
            "WHERE i.campaign_id=? AND i.token_digest=? "
            "AND i.expires_at>datetime('now')",
            (camp["id"], digest),
        ).fetchone()
        if row is None:
            raise ValueError("campaign access code is invalid or expired")
        if row["role"] != row["current_role"]:
            raise ValueError("campaign access code no longer matches the member role")
        return {"campaign": campaign,
                **{k: str(row[k]) for k in ("user_id", "role", "expires_at")}}

def heartbeat(
    campaign: str,
    user_id: str,
    *,
    state: str = "active",
    context: dict[str, Any] | None = None,
) -> None:
    if state not in PRESENCE_STATES:
        raise ValueError(f"state must be one of {PRESENCE_STATES}")
    user_id = _authoritative_actor(user_id, action="presence update")
    with dbutil.connect() as conn:
        camp = _campaign(conn, campaign)
        if _member_role(conn, camp["id"], user_id) is None:
            raise ValueError(f"user {user_id!r} is not a campaign member")
        conn.execute(
            "INSERT INTO campaign_loop_presence"
            "(campaign_id,user_id,state,context_json) VALUES (?,?,?,?) "
            "ON CONFLICT(campaign_id,user_id) DO UPDATE SET "
            "state=excluded.state, context_json=excluded.context_json, "
            "last_seen_at=datetime('now')",
            (camp["id"], user_id, state, _canonical(context or {})),
        )
        conn.commit()

def add_gate_spec(
    campaign: str,
    *,
    ordinal: int,
    name: str,
    gate_kind: str,
    command: str = "",
    required: bool = True,
    config: dict[str, Any] | None = None,
    actor: str | None = None,
) -> int:
    if gate_kind not in GATE_KINDS:
        raise ValueError(f"gate_kind must be one of {GATE_KINDS}")
    if ordinal < 1 or not name.strip():
        raise ValueError("gate ordinal must be positive and name non-empty")
    principal = _authoritative_actor(actor, action="gate specification change")
    with dbutil.connect() as conn:
        camp = _campaign(conn, campaign)
        if not _REPRESENTATIVE_SEEDING.get():
            _require_role(conn, camp["id"], principal, ("owner", "editor"),
                          "only a campaign owner or editor can change gate specifications")
        existing = conn.execute(
            "SELECT ordinal,gate_kind FROM campaign_loop_gate_spec "
            "WHERE campaign_id=? ORDER BY ordinal", (camp["id"],)
        ).fetchall()
        kinds = [(r["ordinal"], str(r["gate_kind"])) for r in existing]
        kinds.append((ordinal, gate_kind))
        ordered_kinds = [kind for _ord, kind in sorted(kinds)]
        if ordered_kinds != sorted(
            ordered_kinds, key=lambda kind: 0 if kind == "deterministic" else 1
        ):
            raise ValueError("deterministic gates must precede LLM gates")
        try:
            cur = conn.execute(
                "INSERT INTO campaign_loop_gate_spec"
                "(campaign_id,ordinal,name,gate_kind,required,command,config_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (camp["id"], ordinal, name, gate_kind, int(required), command,
                 _canonical(config or {})),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"duplicate or invalid gate {name!r}: {exc}") from exc
        conn.commit()
        return cur.lastrowid

def _coerce_work_order(value: WorkOrder | dict[str, Any]) -> WorkOrder:
    return value if isinstance(value, WorkOrder) else WorkOrder(**value)

def _insert_work_order(
    conn: sqlite3.Connection,
    campaign_id: int,
    lane_id: int,
    lane_key: str,
    wo: WorkOrder,
    payload: dict[str, Any],
    revision: int,
    content_digest: str,
    max_review_rounds: int,
    actor: str,
    provenance_json: str,
) -> int:
    specs = conn.execute(
        "SELECT * FROM campaign_loop_gate_spec WHERE campaign_id=? ORDER BY ordinal",
        (campaign_id,),
    ).fetchall()
    det = tuple(r["command"] or r["name"] for r in specs if r["gate_kind"] == "deterministic")
    llm = tuple(r["name"] for r in specs if r["gate_kind"] == "llm")
    contract = to_lane_contract(
        wo, lane_key=lane_key, deterministic_gates=det, llm_gates=llm,
        max_review_rounds=max_review_rounds,
    )
    cur = conn.execute(
        "INSERT INTO campaign_loop_work_order"
        "(lane_id,revision,schema_version,work_order_json,lane_contract,contract_digest,"
        "content_digest,created_by,provenance_json) VALUES (?,?,?,?,?,?,?,?,?)",
        (lane_id, revision, wo.schema_version, _canonical(payload), contract,
         _digest(contract), content_digest, actor, provenance_json),
    )
    return cur.lastrowid

def _source_pin(campaign_row: sqlite3.Row, wo: WorkOrder) -> str:
    repo_pins = [r.base_commit for r in wo.repos if r.base_commit]
    pin = str(campaign_row["base_commit"] or (repo_pins[0] if repo_pins else ""))
    if not pin:
        raise ValueError("campaign/work order has no source pin; refusing an unpinned lane")
    if campaign_row["base_commit"] and repo_pins and any(p != pin for p in repo_pins):
        raise ValueError("work-order repository pin does not match campaign base_commit")
    return pin

def schedule_work_order(
    campaign: str,
    lane_key: str,
    work_order: WorkOrder | dict[str, Any],
    *,
    actor: str,
    provenance: dict[str, Any],
    assignee: str = "",
    finding_slug: str = "",
    min_points: int = 0,
    min_played: int = 1,
    max_rank: int | None = None,
    max_review_rounds: int = 3,
) -> dict[str, Any]:
    """Schedule one ranked work order when it clears the campaign threshold."""
    actor = _authoritative_actor(actor, action="schedule")
    wo = _coerce_work_order(work_order)
    standing = wo.standing
    if standing is None:
        raise ValueError("work order has no tournament standing")
    if standing.played < min_played or standing.points < min_points:
        raise ValueError("work order does not meet the standings threshold")
    if max_rank is not None and (standing.rank < 1 or standing.rank > max_rank):
        raise ValueError("work order does not meet the standings rank threshold")
    if max_review_rounds < 1:
        raise ValueError("max_review_rounds must be at least 1")
    provenance_json = _provenance(provenance, actor=actor)
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        pin = _source_pin(camp, wo)
        finding_id = None
        if finding_slug:
            frow = conn.execute(
                "SELECT id FROM finding WHERE campaign_id=? AND slug=?",
                (camp["id"], finding_slug),
            ).fetchone()
            if frow is None:
                raise LookupError(f"no finding {finding_slug!r} in campaign {campaign!r}")
            finding_id = frow["id"]
        payload = wo.model_dump(mode="json")
        content_digest = _digest({"revision": 1, "work_order": payload})
        try:
            cur = conn.execute(
                "INSERT INTO campaign_loop_lane"
                "(campaign_id,finding_id,lane_key,title,assignee,max_review_rounds,"
                "standing_points,standing_played,standing_rank,source_pin,current_content_digest) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (camp["id"], finding_id, lane_key, wo.title, assignee,
                 max_review_rounds, standing.points, standing.played, standing.rank,
                 pin, content_digest),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"lane {lane_key!r} already exists in campaign {campaign!r}") from exc
        lane_id = cur.lastrowid
        work_order_id = _insert_work_order(
            conn, camp["id"], lane_id, lane_key, wo, payload, 1, content_digest,
            max_review_rounds, actor, provenance_json,
        )
        if assignee:
            conn.execute(
                "INSERT INTO campaign_loop_assignment"
                "(lane_id,assignee,assigned_by,provenance_json) VALUES (?,?,?,?)",
                (lane_id, assignee, actor, provenance_json),
            )
        _insert_activity(
            conn, camp["id"], lane_id, actor,
            "lane_scheduled",
            {"lane": lane_key, "work_order_id": work_order_id,
             "standing": standing.model_dump()},
            provenance_json,
        )
        conn.commit()
        return get_lane(campaign, lane_key)

def get_lane(campaign: str, lane_key: str) -> dict[str, Any]:
    with dbutil.connect() as conn:
        lane = _lane(conn, campaign, lane_key)
        out = dict(lane)
        work = _latest_work_order(conn, lane["id"])
        out["work_order"] = _as_dict(work, ("work_order_json", "provenance_json"))
        out["fresh"] = _fresh_in_conn(conn, lane)
        return out

def start_lane(
    campaign: str,
    lane_key: str,
    *,
    actor: str,
    provenance: dict[str, Any],
) -> None:
    """Move a queued lane into human/agent work with an audited handoff."""
    principal, provenance_json = _principal(actor, provenance, action="lane start")
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        if lane["status"] != "queued":
            raise ValueError(f"lane must be queued to start, not {lane['status']}")
        role = _member_role(conn, lane["campaign_id"], principal)
        if principal != str(lane["assignee"] or "") and role not in ("owner", "editor"):
            raise ValueError("only the assignee or a campaign owner/editor can start a lane")
        if not str(lane["assignee"] or "").strip():
            raise ValueError("assign the lane before starting it")
        _set_lane_status(conn, lane["id"], "working")
        _insert_activity(
            conn, lane["campaign_id"], lane["id"], principal, "lane_started",
            {"lane": lane_key, "assignee": lane["assignee"]}, provenance_json,
            (str(lane["assignee"]),),
        )
        conn.commit()

def _required_gates_pass(
    conn: sqlite3.Connection, lane: sqlite3.Row, work: sqlite3.Row, gate_kind: str | None = None
) -> bool:
    return _required_pass(
        conn, "campaign_loop_gate_spec", lane["campaign_id"], _gate_results(conn, lane, work),
        gate_kind,
    )

def _reviewer_minimum(conn: sqlite3.Connection, campaign_id: int) -> int:
    minimum = 1
    rows = conn.execute(
        "SELECT config_json FROM campaign_loop_gate_spec "
        "WHERE campaign_id=? AND gate_kind='llm' ORDER BY ordinal",
        (campaign_id,),
    ).fetchall()
    for row in rows:
        try:
            configured = int(json.loads(row["config_json"]).get("minimum_reviewers", 0))
        except (TypeError, ValueError, json.JSONDecodeError):
            configured = 0
        minimum = max(minimum, configured)
    return minimum

def record_gate(
    campaign: str,
    lane_key: str,
    gate_name: str,
    *,
    verdict: str,
    actor: str,
    provenance: dict[str, Any],
    output: dict[str, Any] | None = None,
) -> int:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    actor, provenance_json = _principal(actor, provenance, action="gate result")
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        if lane["status"] in ("exhausted", "excluded", "shipped"):
            raise ValueError(f"lane is {lane['status']}; gates are closed")
        work = _latest_work_order(conn, lane["id"])
        spec = conn.execute(
            "SELECT * FROM campaign_loop_gate_spec WHERE campaign_id=? AND name=?",
            (lane["campaign_id"], gate_name),
        ).fetchone()
        if spec is None:
            raise LookupError(f"no gate {gate_name!r} in campaign {campaign!r}")
        blocked = _blocked_predecessors(
            conn, "campaign_loop_gate_spec", lane["campaign_id"], spec["ordinal"],
            _gate_results(conn, lane, work),
        )
        if blocked:
            raise ValueError(f"preceding required gates have not passed: {', '.join(blocked)}")
        if spec["gate_kind"] == "llm":
            try:
                gate_config = json.loads(spec["config_json"])
            except json.JSONDecodeError:
                gate_config = {}
            evaluation_role = gate_config.get("evaluation_role")
            if evaluation_role == "reviewer":
                required_reviewers = max(1, int(gate_config.get("minimum_reviewers", 1)))
                reviewer_count = _reviewer_count(conn, lane, work)
                if reviewer_count < required_reviewers:
                    raise ValueError(
                        f"LLM gate requires {required_reviewers} fresh reviewer "
                        f"evaluations; found {reviewer_count}"
                    )
            elif evaluation_role == "synthesis":
                synthesis = _latest_synthesis(conn, lane, work)
                if synthesis is None:
                    raise ValueError("LLM gate requires a fresh synthesis evaluation")
                if synthesis["verdict"] != verdict:
                    raise ValueError(
                        "LLM gate verdict must match the fresh synthesis evaluation"
                    )
        try:
            cur = conn.execute(
                "INSERT INTO campaign_loop_gate_run"
                "(lane_id,work_order_id,round_no,ordinal,gate_name,gate_kind,verdict,"
                "output_json,provenance_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (lane["id"], work["id"], lane["current_round"], spec["ordinal"],
                 spec["name"], spec["gate_kind"], verdict, _canonical(output or {}),
                 provenance_json),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("gate already recorded for the current work-order revision") from exc
        if verdict == "FAIL" and spec["required"]:
            next_status = _repair_or_exhausted(lane)
        elif _required_gates_pass(conn, lane, work) or _required_gates_pass(
            conn, lane, work, "deterministic"
        ):
            next_status = "review"
        else:
            next_status = "gating"
        _set_lane_status(conn, lane["id"], next_status)
        _insert_activity(
            conn, lane["campaign_id"], lane["id"],
            actor, "gate_recorded",
            {"gate": gate_name, "kind": spec["gate_kind"], "verdict": verdict,
             "work_order_id": work["id"]},
            provenance_json,
        )
        conn.commit()
        return cur.lastrowid

def record_evaluation(
    campaign: str,
    lane_key: str,
    *,
    reviewer: str,
    role: str,
    verdict: str,
    blockers: list[str] | None,
    rubric_name: str,
    rubric_digest: str,
    provenance: dict[str, Any],
    parent_evaluation_id: int | None = None,
) -> int:
    if role not in EVALUATION_ROLES or verdict not in VERDICTS:
        raise ValueError("invalid evaluation role or verdict")
    reviewer = _authoritative_actor(reviewer, action="evaluation")
    blocker_rows = [b.strip() for b in blockers or [] if b.strip()]
    if verdict == "FAIL" and not blocker_rows:
        raise ValueError("FAIL evaluations require at least one blocker")
    if not rubric_name.strip() or not rubric_digest.strip():
        raise ValueError("rubric_name and rubric_digest are required")
    provenance_json = _provenance(provenance, actor=reviewer)
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        work = _latest_work_order(conn, lane["id"])
        if lane["status"] != "review" or not _required_gates_pass(
            conn, lane, work, "deterministic"
        ):
            raise ValueError("all required deterministic gates must pass before evaluation")
        if parent_evaluation_id is not None:
            parent = conn.execute(
                "SELECT lane_id FROM campaign_loop_evaluation WHERE id=?",
                (parent_evaluation_id,),
            ).fetchone()
            if parent is None or parent["lane_id"] != lane["id"]:
                raise ValueError("parent evaluation does not belong to this lane")
        if role == "synthesis":
            reviewer_count = _reviewer_count(conn, lane, work)
            minimum_reviewers = _reviewer_minimum(conn, lane["campaign_id"])
            if reviewer_count < minimum_reviewers:
                raise ValueError(
                    f"synthesis requires {minimum_reviewers} fresh reviewer "
                    f"evaluations; found {reviewer_count}"
                )
        cur = conn.execute(
            "INSERT INTO campaign_loop_evaluation"
            "(lane_id,work_order_id,round_no,reviewer,role,verdict,blockers_json,"
            "rubric_name,rubric_digest,parent_evaluation_id,provenance_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (lane["id"], work["id"], lane["current_round"], reviewer, role,
             verdict, _canonical(blocker_rows), rubric_name, rubric_digest,
             parent_evaluation_id, provenance_json),
        )
        status = "review"
        if role == "synthesis" and verdict == "FAIL":
            status = _repair_or_exhausted(lane)
        _set_lane_status(conn, lane["id"], status)
        _insert_activity(
            conn, lane["campaign_id"], lane["id"],
            reviewer, "evaluation_recorded",
            {"evaluation_id": cur.lastrowid, "role": role,
             "verdict": verdict, "blockers": blocker_rows,
             "work_order_id": work["id"]},
            provenance_json,
        )
        conn.commit()
        return cur.lastrowid

def submit_repair(
    campaign: str,
    lane_key: str,
    *,
    actor: str,
    provenance: dict[str, Any],
    work_order: WorkOrder | dict[str, Any] | None = None,
    reuse_latest: bool = False,
) -> dict[str, Any]:
    if (work_order is None) == (not reuse_latest):
        raise ValueError("provide exactly one of work_order or reuse_latest=True")
    actor, provenance_json = _principal(actor, provenance, action="repair submission")
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        if lane["status"] != "repair":
            raise ValueError(f"lane must be in repair, not {lane['status']}")
        previous = _latest_work_order(conn, lane["id"])
        payload = json.loads(previous["work_order_json"]) if reuse_latest else _coerce_work_order(work_order).model_dump(mode="json")
        wo = WorkOrder(**payload)
        _source_pin(_campaign(conn, campaign), wo)
        next_round = lane["current_round"] + 1
        if next_round > lane["max_review_rounds"]:
            raise ValueError("bounded review limit reached")
        revision = previous["revision"] + 1
        content_digest = _digest({"revision": revision, "work_order": payload})
        work_order_id = _insert_work_order(
            conn, lane["campaign_id"], lane["id"], lane_key, wo, payload, revision,
            content_digest, lane["max_review_rounds"], actor, provenance_json,
        )
        conn.execute(
            "UPDATE campaign_loop_lane SET status='working',current_round=?,"
            "current_content_digest=?,updated_at=datetime('now') WHERE id=?",
            (next_round, content_digest, lane["id"]),
        )
        _insert_activity(
            conn, lane["campaign_id"], lane["id"],
            actor, "repair_submitted",
            {"revision": revision, "work_order_id": work_order_id,
             "same_lane": True, "assignee": lane["assignee"]},
            provenance_json,
        )
        conn.commit()
    return get_lane(campaign, lane_key)

def _fresh_in_conn(conn: sqlite3.Connection, lane: sqlite3.Row) -> bool:
    stamp = conn.execute(
        "SELECT content_digest,work_order_id FROM campaign_loop_validation_stamp "
        "WHERE lane_id=? ORDER BY id DESC LIMIT 1", (lane["id"],)
    ).fetchone()
    if stamp is None or stamp["content_digest"] != lane["current_content_digest"]:
        return False
    work = _latest_work_order(conn, lane["id"])
    return stamp["work_order_id"] == work["id"]

def is_fresh(campaign: str, lane_key: str) -> bool:
    with dbutil.connect() as conn:
        return _fresh_in_conn(conn, _lane(conn, campaign, lane_key))

def stamp_validation(
    campaign: str,
    lane_key: str,
    *,
    validated_by: str,
    provenance: dict[str, Any],
) -> int:
    validated_by, provenance_json = _principal(validated_by, provenance, action="validation stamp")
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        work = _latest_work_order(conn, lane["id"])
        if work["content_digest"] != lane["current_content_digest"]:
            raise ValueError("cannot stamp: current content does not match latest work order")
        if not _required_gates_pass(conn, lane, work):
            raise ValueError("cannot stamp: required gates have not passed")
        synthesis = _latest_synthesis(conn, lane, work)
        if synthesis is None or synthesis["verdict"] != "PASS":
            raise ValueError("cannot stamp: current revision lacks a PASS synthesis")
        cur = conn.execute(
            "INSERT INTO campaign_loop_validation_stamp"
            "(lane_id,work_order_id,content_digest,validated_by,provenance_json) "
            "VALUES (?,?,?,?,?)",
            (lane["id"], work["id"], lane["current_content_digest"],
             validated_by, provenance_json),
        )
        _set_lane_status(conn, lane["id"], "ready_for_union")
        _insert_activity(
            conn, lane["campaign_id"], lane["id"],
            validated_by, "validation_stamped",
            {"stamp_id": cur.lastrowid,
             "content_digest": lane["current_content_digest"]},
            provenance_json,
        )
        conn.commit()
        return cur.lastrowid

def assign_lane(
    campaign: str,
    lane_key: str,
    *,
    assignee: str,
    assigned_by: str,
    provenance: dict[str, Any],
) -> int:
    assigned_by, provenance_json = _principal(assigned_by, provenance, action="lane assignment")
    with dbutil.connect(immediate=True) as conn:
        lane = _lane(conn, campaign, lane_key)
        _require_role(conn, lane["campaign_id"], assigned_by, ("owner", "editor"),
                      "only a campaign owner or editor can assign lanes")
        if _member_role(conn, lane["campaign_id"], assignee) is None:
            raise ValueError(f"assignee {assignee!r} is not a campaign member")
        cur = conn.execute(
            "INSERT INTO campaign_loop_assignment"
            "(lane_id,assignee,assigned_by,provenance_json) VALUES (?,?,?,?)",
            (lane["id"], assignee, assigned_by, provenance_json),
        )
        conn.execute(
            "UPDATE campaign_loop_lane SET assignee=?,updated_at=datetime('now') WHERE id=?",
            (assignee, lane["id"]),
        )
        _insert_activity(
            conn, lane["campaign_id"], lane["id"],
            assigned_by, "lane_assigned",
            {"assignee": assignee}, provenance_json,
            (assignee,),
        )
        conn.commit()
        return cur.lastrowid

def add_comment(
    campaign: str,
    *,
    author: str,
    body: str,
    provenance: dict[str, Any],
    lane_key: str = "",
    evaluation_id: int | None = None,
) -> int:
    if not body.strip():
        raise ValueError("comment body must be non-empty")
    author, provenance_json = _principal(author, provenance, action="comment")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        if _member_role(conn, camp["id"], author) is None:
            raise ValueError(f"author {author!r} is not a campaign member")
        lane_id = int(_lane(conn, campaign, lane_key)["id"]) if lane_key else None
        if evaluation_id is not None:
            erow = conn.execute(
                "SELECT l.campaign_id FROM campaign_loop_evaluation e "
                "JOIN campaign_loop_lane l ON l.id=e.lane_id WHERE e.id=?",
                (evaluation_id,),
            ).fetchone()
            if erow is None or erow["campaign_id"] != camp["id"]:
                raise ValueError("evaluation does not belong to campaign")
        cur = conn.execute(
            "INSERT INTO campaign_loop_comment"
            "(campaign_id,lane_id,evaluation_id,author,body,provenance_json) "
            "VALUES (?,?,?,?,?,?)",
            (camp["id"], lane_id, evaluation_id, author, body.strip(), provenance_json),
        )
        mentions = {
            user
            for user in set(MENTION_RE.findall(body))
            if _member_role(conn, camp["id"], user) is not None
        }
        _insert_activity(
            conn, camp["id"], lane_id, author,
            "comment_added",
            {"comment_id": cur.lastrowid, "evaluation_id": evaluation_id,
             "mentions": sorted(mentions)},
            provenance_json, mentions,
        )
        conn.commit()
        return cur.lastrowid

def list_notifications(recipient: str, *, status: str = "unread") -> list[dict[str, Any]]:
    if status not in ("unread", "read", "all"):
        raise ValueError("status must be unread, read, or all")
    recipient = _authoritative_actor(recipient, action="notification read")
    with dbutil.connect() as conn:
        where = "n.recipient=?" + ("" if status == "all" else " AND n.status=?")
        args: tuple[Any, ...] = (recipient,) if status == "all" else (recipient, status)
        rows = conn.execute(
            "SELECT n.*,a.event_type,a.actor,a.detail_json FROM campaign_loop_notification n "
            "JOIN campaign_loop_activity a ON a.id=n.activity_id WHERE " + where +
            " ORDER BY n.id DESC", args,
        ).fetchall()
        return [_as_dict(r, ("detail_json",)) for r in rows]

def mark_notification_read(notification_id: int, *, recipient: str) -> bool:
    recipient = _authoritative_actor(recipient, action="notification acknowledgement")
    with dbutil.connect() as conn:
        cur = conn.execute(
            "UPDATE campaign_loop_notification SET status='read',read_at=datetime('now') "
            "WHERE id=? AND recipient=? AND status='unread'",
            (notification_id, recipient),
        )
        conn.commit()
        return cur.rowcount == 1

def add_union_gate_spec(
    campaign: str,
    *,
    ordinal: int,
    name: str,
    command: str = "",
    required: bool = True,
    config: dict[str, Any] | None = None,
    actor: str | None = None,
) -> int:
    """Declare an ordered deterministic gate for the assembled union."""
    if ordinal < 1 or not name.strip():
        raise ValueError("union gate ordinal must be positive and name non-empty")
    principal = _authoritative_actor(actor, action="union gate specification change")
    with dbutil.connect() as conn:
        camp = _campaign(conn, campaign)
        if not _REPRESENTATIVE_SEEDING.get():
            _require_role(conn, camp["id"], principal, ("owner", "editor"),
                          "only a campaign owner or editor can change union gates")
        try:
            cur = conn.execute(
                "INSERT INTO campaign_loop_union_gate_spec"
                "(campaign_id,ordinal,name,required,command,config_json) "
                "VALUES (?,?,?,?,?,?)",
                (camp["id"], ordinal, name, int(required), command, _canonical(config or {})),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"duplicate or invalid union gate {name!r}: {exc}") from exc
        conn.commit()
        return cur.lastrowid

def record_union_gate(
    campaign: str,
    union_id: int,
    gate_name: str,
    *,
    verdict: str,
    actor: str,
    provenance: dict[str, Any],
    output: dict[str, Any] | None = None,
) -> int:
    """Append one union-gate result and make the union ready only when green."""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    actor, provenance_json = _principal(actor, provenance, action="union gate result")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        _union(conn, camp["id"], union_id, status="gating",
               error="union is not accepting gate results")
        spec = conn.execute(
            "SELECT * FROM campaign_loop_union_gate_spec WHERE campaign_id=? AND name=?",
            (camp["id"], gate_name),
        ).fetchone()
        if spec is None:
            raise LookupError(f"no union gate {gate_name!r} in campaign {campaign!r}")
        results = _verdicts(
            conn, "SELECT ordinal,verdict FROM campaign_loop_union_gate_run WHERE union_id=?",
            union_id,
        )
        blocked = _blocked_predecessors(
            conn, "campaign_loop_union_gate_spec", camp["id"], spec["ordinal"], results
        )
        if blocked:
            raise ValueError(
                f"preceding required union gates have not passed: {', '.join(blocked)}"
            )
        try:
            cur = conn.execute(
                "INSERT INTO campaign_loop_union_gate_run"
                "(union_id,ordinal,gate_name,verdict,output_json,provenance_json) "
                "VALUES (?,?,?,?,?,?)",
                (union_id, spec["ordinal"], gate_name, verdict, _canonical(output or {}),
                 provenance_json),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("union gate already recorded") from exc
        results[spec["ordinal"]] = verdict
        ready = _required_pass(conn, "campaign_loop_union_gate_spec", camp["id"], results)
        if ready:
            conn.execute(
                "UPDATE campaign_loop_union SET status='ready' WHERE id=?", (union_id,)
            )
        _insert_activity(
            conn, camp["id"], None, actor,
            "union_gate_recorded",
            {"union_id": union_id, "gate": gate_name, "verdict": verdict,
             "ready": ready},
            provenance_json,
        )
        conn.commit()
        return cur.lastrowid

def create_union(
    campaign: str,
    *,
    actor: str,
    provenance: dict[str, Any],
    lane_keys: list[str] | None = None,
) -> dict[str, Any]:
    actor, provenance_json = _principal(actor, provenance, action="union creation")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        if not conn.execute(
            "SELECT id FROM campaign_loop_union_gate_spec WHERE campaign_id=?",
            (camp["id"],),
        ).fetchall():
            raise ValueError("union has no deterministic gate specification")
        if lane_keys:
            lanes = [_lane(conn, campaign, key) for key in lane_keys]
        else:
            lanes = conn.execute(
                "SELECT * FROM campaign_loop_lane WHERE campaign_id=? "
                "AND status='ready_for_union' ORDER BY lane_key", (camp["id"],)
            ).fetchall()
        if not lanes:
            raise ValueError("union has no lanes")
        members = []
        for lane in lanes:
            if lane["status"] != "ready_for_union" or not _fresh_in_conn(conn, lane):
                raise ValueError(f"lane {lane['lane_key']!r} is not fresh and ready")
            work = _latest_work_order(conn, lane["id"])
            members.append({
                "lane_id": lane["id"], "lane_key": lane["lane_key"],
                "work_order_id": work["id"],
                "content_digest": lane["current_content_digest"],
            })
        revision = conn.execute(
            "SELECT COALESCE(MAX(revision),0)+1 FROM campaign_loop_union WHERE campaign_id=?",
            (camp["id"],),
        ).fetchone()[0]
        union_digest = _digest({"campaign": campaign, "revision": revision, "members": members})
        cur = conn.execute(
            "INSERT INTO campaign_loop_union"
            "(campaign_id,revision,content_digest,members_json,created_by,provenance_json) "
            "VALUES (?,?,?,?,?,?)",
            (camp["id"], revision, union_digest, _canonical(members), actor, provenance_json),
        )
        _insert_activity(
            conn, camp["id"], None, actor,
            "union_created",
            {"union_id": cur.lastrowid, "revision": revision,
             "content_digest": union_digest, "lane_count": len(members),
             "status": "gating"},
            provenance_json,
        )
        conn.commit()
        return {"id": cur.lastrowid, "revision": revision,
                "content_digest": union_digest, "members": members, "status": "gating"}

def approve_ship(
    campaign: str,
    union_id: int,
    *,
    decision: str,
    approver: str,
    provenance: dict[str, Any],
    scope: dict[str, Any] | None = None,
    reason: str = "",
) -> int:
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be approve or reject")
    approver, provenance_json = _principal(approver, provenance, action="ship approval")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        union = _union(conn, camp["id"], union_id, status="ready",
                       error="union is not ready for approval")
        _require_role(conn, camp["id"], approver, ("owner",),
                      "only a campaign owner can approve shipping")
        cur = conn.execute(
            "INSERT INTO campaign_loop_ship_approval"
            "(union_id,decision,approver,scope_json,union_digest,reason,provenance_json) "
            "VALUES (?,?,?,?,?,?,?)",
            (union_id, decision, approver, _canonical(scope or {}),
             union["content_digest"], reason, provenance_json),
        )
        _insert_activity(
            conn, camp["id"], None, approver,
            "ship_decision",
            {"union_id": union_id, "decision": decision, "reason": reason},
            provenance_json,
        )
        conn.commit()
        return cur.lastrowid

def ship_union(
    campaign: str,
    union_id: int,
    *,
    actor: str,
    provenance: dict[str, Any],
) -> None:
    actor, provenance_json = _principal(actor, provenance, action="ship")
    with dbutil.connect(immediate=True) as conn:
        camp = _campaign(conn, campaign)
        union = _union(conn, camp["id"], union_id, status="ready", error="union is not ready")
        approval = conn.execute(
            "SELECT * FROM campaign_loop_ship_approval WHERE union_id=? "
            "ORDER BY id DESC LIMIT 1", (union_id,)
        ).fetchone()
        if (approval is None or approval["decision"] != "approve" or
                approval["union_digest"] != union["content_digest"]):
            raise ValueError("fresh explicit ship approval is required")
        members = json.loads(union["members_json"])
        for member in members:
            lane = conn.execute(
                "SELECT * FROM campaign_loop_lane WHERE id=?", (member["lane_id"],)
            ).fetchone()
            if (lane is None or lane["current_content_digest"] != member["content_digest"]
                    or not _fresh_in_conn(conn, lane)):
                raise ValueError(f"lane {member['lane_key']!r} changed after union validation")
        conn.execute(
            "UPDATE campaign_loop_union SET status='shipped',shipped_at=datetime('now') "
            "WHERE id=?", (union_id,)
        )
        conn.executemany(
            "UPDATE campaign_loop_lane SET status='shipped',updated_at=datetime('now') "
            "WHERE id=?", [(m["lane_id"],) for m in members]
        )
        _insert_activity(
            conn, camp["id"], None, actor,
            "union_shipped", {"union_id": union_id},
            provenance_json,
        )
        conn.commit()

def campaign_state(campaign: str) -> dict[str, Any]:
    with dbutil.connect() as conn:
        camp = _campaign(conn, campaign)
        lanes = [dict(r) for r in conn.execute(
            "SELECT * FROM campaign_loop_lane WHERE campaign_id=? ORDER BY lane_key",
            (camp["id"],),
        ).fetchall()]
        for lane in lanes:
            lane["fresh"] = _fresh_in_conn(conn, lane)
        def rows(
            table: str, json_fields: tuple[str, ...] = (), order: str = "id", via_union: bool = False
        ) -> list[dict[str, Any]]:
            source = (
                f"r.* FROM {table} r JOIN campaign_loop_union u ON u.id=r.union_id WHERE u.campaign_id=?"
                if via_union else f"* FROM {table} WHERE campaign_id=?"
            )
            return [_as_dict(r, json_fields) for r in conn.execute(
                f"SELECT {source} ORDER BY {order}", (camp["id"],),
            ).fetchall()]
        return {
            "campaign": dict(camp),
            "lanes": lanes,
            "gate_specs": rows("campaign_loop_gate_spec", ("config_json",)),
            "members": rows("campaign_loop_member", order="user_id"),
            "presence": rows("campaign_loop_presence", ("context_json",), "user_id"),
            "comments": rows("campaign_loop_comment", ("provenance_json",)),
            "activity": rows("campaign_loop_activity", ("detail_json", "provenance_json")),
            "union_gate_specs": rows("campaign_loop_union_gate_spec", ("config_json",)),
            "unions": rows("campaign_loop_union", ("members_json", "provenance_json")),
            "union_gate_runs": rows("campaign_loop_union_gate_run", ("output_json", "provenance_json"),
                                    "r.union_id,r.ordinal", True),
            "ship_approvals": rows("campaign_loop_ship_approval", ("scope_json", "provenance_json"),
                                   "r.id", True),
        }

def seed_representative_replay(
    campaign: str = "unity-explorer-sep04-representative",
) -> dict[str, Any]:
    """Materialize the explicitly marked demo fixture under a private identity scope."""
    token = _REPRESENTATIVE_SEEDING.set(True)
    try:
        return _seed_representative_replay(campaign)
    finally:
        _REPRESENTATIVE_SEEDING.reset(token)

def _seed_representative_replay(
    campaign: str = "unity-explorer-sep04-representative",
) -> dict[str, Any]:
    """Seed an explicitly representative (not forensic) ten-lane replay."""
    init()
    from bin import campaigns as campaigns_mod
    from bin import catalog

    provenance = {
        "actor": "replay-seeder", "source": "operator-supplied-campaign-report",
        "data_class": "representative_replay",
        "caveat": "unknown lane identities, exact pin and timings were not supplied",
    }

    def as_actor(actor: str) -> dict[str, Any]:
        return {**provenance, "actor": actor}

    def replay_state() -> dict[str, Any]:
        normalize_replay_inbox()
        state = campaign_state(campaign)
        latest_union = state["unions"][-1] if state["unions"] else None
        state["representative_replay"] = {
            "is_production_record": False,
            "reported_facts": {
                "lanes": 10, "duration_hours": 8, "reviewers_per_cohort": 5,
                "synthesis_per_cohort": 1, "maximum_review_rounds": 3,
            },
            "unknowns_not_invented": [
                "production lane slugs", "exact pin", "per-lane timing",
            ],
            "union_id": latest_union["id"] if latest_union else None,
            "ship_status": (
                "awaiting explicit user approval"
                if latest_union and latest_union["status"] == "ready"
                else latest_union["status"] if latest_union else "not assembled"
            ),
        }
        return state

    def normalize_replay_inbox() -> None:
        final_body = (
            "@operator Union gates are green; the replay is waiting for your "
            "explicit ship decision."
        )
        with dbutil.connect() as conn:
            camp = _campaign(conn, campaign)
            conn.execute(
                "UPDATE campaign_loop_notification SET status='read', "
                "read_at=COALESCE(read_at, datetime('now')) WHERE campaign_id=? "
                "AND activity_id IN (SELECT id FROM campaign_loop_activity "
                "WHERE campaign_id=? AND event_type<>'comment_added')",
                (camp["id"], camp["id"]),
            )
            exists = conn.execute(
                "SELECT 1 FROM campaign_loop_comment WHERE campaign_id=? AND body=?",
                (camp["id"], final_body),
            ).fetchone()
            conn.commit()
        if exists is None:
            add_comment(
                campaign,
                author="review-lead",
                body=final_body,
                provenance=as_actor("review-lead"),
            )

    try:
        catalog.get_project("unity-explorer")
    except LookupError:
        catalog.create_project(
            name="unity-explorer",
            description="Representative campaign replay; not production evidence",
            metadata={"data_class": "representative_replay"},
        )
    try:
        existing_campaign = campaigns_mod.get_campaign(campaign)
        with dbutil.connect() as conn:
            camp = _campaign(conn, campaign)
            lane_count = conn.execute(
                "SELECT count(*) FROM campaign_loop_lane WHERE campaign_id=?", (camp["id"],)
            ).fetchone()[0]
            replay_lane_count = conn.execute(
                "SELECT count(DISTINCT l.id) FROM campaign_loop_lane l "
                "JOIN campaign_loop_work_order w ON w.lane_id=l.id "
                "WHERE l.campaign_id=? AND json_extract(w.provenance_json, "
                "'$.data_class')='representative_replay'", (camp["id"],),
            ).fetchone()[0]
        if (
            existing_campaign["base_commit"] != "UNAVAILABLE_IN_SUPPLIED_REPORT"
            or lane_count == 0
            or replay_lane_count != lane_count
        ):
            raise ValueError(
                f"refusing to seed representative data into non-replay campaign {campaign!r}"
            )
        return replay_state()
    except LookupError:
        campaigns_mod.create_campaign(
            project="unity-explorer", name=campaign, kind="bugsweep",
            objective="Representative replay of /bug-campaign multi",
            time_window="last two weeks (as requested in the supplied report)",
            base_commit="UNAVAILABLE_IN_SUPPLIED_REPORT",
        )
    for user, role in (("operator", "owner"), ("review-lead", "reviewer"),
                       ("colleague", "editor")):
        add_member(campaign, user, role=role, actor="replay-seeder")
    for ordinal, name, kind, command, config in (
        (1, "contract-check", "deterministic", "verify pinned scope and contract", {}),
        (2, "test-and-lint", "deterministic", "run repository deterministic gates", {}),
        (3, "five-reviewer-cohort", "llm", "", {
            "evaluation_role": "reviewer", "minimum_reviewers": 5,
        }),
        (4, "synthesis", "llm", "", {"evaluation_role": "synthesis"}),
    ):
        add_gate_spec(
            campaign, ordinal=ordinal, name=name, gate_kind=kind,
            command=command, config=config, actor="replay-seeder",
        )
    for ordinal, name, command in (
        (1, "parity-audit", "run parity audit across the assembled lanes"),
        (2, "union-consistency", "run the combined suite and cross-lane consistency checks"),
    ):
        add_union_gate_spec(
            campaign, ordinal=ordinal, name=name, command=command, actor="replay-seeder"
        )
    rubric_digest = _digest({"protocol": "target-repo-at-pin", "reviewers": 5, "synthesis": 1})
    supplied_blockers = {
        1: "dead cancellation guard",
        2: "validation claimed for a run that never executed",
        3: "deterministically detectable blocker (exact production wording unavailable)",
    }

    def gates(lane_key: str, names: tuple[str, ...], output: dict[str, Any]) -> None:
        for gate_name in names:
            record_gate(
                campaign, lane_key, gate_name, verdict="PASS", actor="replay-seeder",
                provenance=provenance, output=output,
            )

    def evaluate(lane_key: str, reviewer: str, role: str, blocker: str) -> None:
        record_evaluation(
            campaign, lane_key, reviewer=reviewer, role=role,
            verdict="FAIL" if blocker else "PASS", blockers=[blocker] if blocker else [],
            rubric_name="target-repo-protocol", rubric_digest=rubric_digest,
            provenance=provenance,
        )

    for number in range(1, 11):
        lane_key = f"representative-lane-{number:02d}"
        draft = WorkOrderDraft(
            title=f"Representative lane {number:02d} — production slug unavailable",
            goal="Exercise the documented pinned, test-first bug-campaign lane loop.",
            plan="Reconstruct workflow mechanics only; do not infer production bug details.",
            work_type="bug-fix",
            evidence="Operator supplied aggregate workflow facts; lane-specific evidence unavailable.",
            files=[f"<scope-unavailable>/lane-{number:02d}"],
            acceptance_criteria=["RED, GREEN, deterministic gates, cohort review and synthesis recorded"],
            risks=["Representative data must not be presented as a forensic production record"],
        )
        wo = finalize_work_order(
            draft, domain="representative-bug-campaign", created_at="2026-09-04",
            models=[], repos=[RepoSnapshot(
                root="decentraland/unity-explorer",
                remote="https://github.com/decentraland/unity-explorer",
                base_commit="UNAVAILABLE_IN_SUPPLIED_REPORT",
            )],
            standing=TournamentStanding(points=1, played=1, rank=number, rounds=1,
                                        pool_id="representative-order"),
        )
        schedule_work_order(
            campaign, lane_key, wo, actor="replay-seeder", provenance=provenance,
            assignee=f"lane-agent-{number:02d}", min_played=1,
        )
        for attempt in range(2 if number in supplied_blockers else 1):
            output = {"data_class": "representative_replay", "attempt": attempt + 1}
            gates(lane_key, ("contract-check", "test-and-lint"), output)
            failed = number in supplied_blockers and attempt == 0
            blocker = supplied_blockers[number] if failed else ""
            for reviewer_no in range(1, 6):
                evaluate(lane_key, f"reviewer-{reviewer_no}", "reviewer",
                         blocker if reviewer_no == 1 else "")
            evaluate(lane_key, "review-lead", "synthesis", blocker)
            if failed:
                submit_repair(
                    campaign, lane_key, actor=f"lane-agent-{number:02d}",
                    provenance=as_actor(f"lane-agent-{number:02d}"),
                    reuse_latest=True,
                )
            else:
                gates(lane_key, ("five-reviewer-cohort", "synthesis"), output)
        stamp_validation(
            campaign, lane_key, validated_by="review-lead", provenance=provenance
        )
    add_comment(
        campaign, author="operator",
        body="@colleague Representative replay is ready to inspect; publish remains user-gated.",
        provenance=as_actor("operator"),
    )
    union = create_union(campaign, actor="replay-seeder", provenance=provenance)
    for gate_name in ("parity-audit", "union-consistency"):
        record_union_gate(
            campaign, union["id"], gate_name, verdict="PASS",
            actor="replay-seeder", provenance=provenance,
            output={"data_class": "representative_replay"},
        )
    return replay_state()

def _load_json(value: str) -> Any:
    if value == "-":
        return json.load(sys.stdin)
    path = Path(value)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else json.loads(value)

def _cli_provenance(args: argparse.Namespace, actor: str | None) -> dict[str, Any]:
    provenance = {"actor": actor, "source": args.source, "transport": "campaign-loop-cli"}
    trace_id = getattr(args, "trace_id", "")
    if trace_id:
        provenance["langfuse_trace_id"] = trace_id
    return provenance

def _parser() -> argparse.ArgumentParser:
    def repair(sp: argparse.ArgumentParser) -> None:
        group = sp.add_mutually_exclusive_group(required=True)
        group.add_argument("--work-order")
        group.add_argument("--reuse-latest", action="store_true")

    req: dict[str, Any] = {"required": True}
    C, L, A, S = ("--campaign", req), ("--lane", req), ("--actor", {}), ("--source", req)
    U = ("--union-id", {"type": int, **req})
    V = ("--verdict", {"choices": VERDICTS, **req})
    G, OJ = ("--gate", req), ("--output-json", {"default": "{}"})
    ORD, NAME = ("--ordinal", {"type": int, **req}), ("--name", req)
    CMD, OPT = ("--command", {"default": ""}), ("--optional", {"action": "store_true"})
    USER, ROLE = ("--user", req), ("--role", {"choices": MEMBER_ROLES, **req})
    return subcommands(__doc__, [(name, specs) for name, *specs in (
        ("init",),
        ("add-gate", C, ORD, NAME, ("--kind", {"choices": GATE_KINDS, **req}), CMD, OPT, A),
        ("add-union-gate", C, ORD, NAME, CMD, OPT, A),
        ("schedule", C, L, ("--work-order", req), A, S, ("--assignee", {"default": ""}),
         ("--min-points", {"type": int, "default": 0}),
         ("--min-played", {"type": int, "default": 1}), ("--max-rank", {"type": int}),
         ("--max-review-rounds", {"type": int, "default": 3})),
        ("start", C, L, A, S),
        ("gate", C, L, G, V, A, S, OJ),
        ("evaluate", C, L, ("--reviewer", {}), ("--role", {"choices": EVALUATION_ROLES, **req}),
         V, ("--blocker", {"action": "append", "default": []}), ("--rubric-name", req),
         ("--rubric-digest", req), S, ("--trace-id", {"default": ""})),
        ("repair", C, L, repair, A, S),
        ("stamp", C, L, A, S),
        ("union", C, ("--lane", {"action": "append"}), A, S),
        ("union-gate", C, U, G, V, A, S, OJ),
        ("approve-ship", C, U, ("--approver", {}),
         ("--decision", {"choices": ("approve", "reject"), **req}),
         ("--scope-json", {"default": "{}"}), ("--reason", {"default": ""}), S),
        ("ship", C, U, A, S),
        ("member", C, USER, ROLE, ("--mute", {"action": "store_true"}), A),
        ("invite", C, USER, ROLE, ("--expires-hours", {"type": int, "default": 168}), A, S),
        ("redeem-invite", C, ("--token", req)),
        ("assign", C, L, ("--assignee", req), A, S),
        ("presence", C, ("--user", {}), ("--state", {"choices": PRESENCE_STATES, **req}),
         ("--context-json", {"default": "{}"})),
        ("comment", C, ("--lane", {"default": ""}), ("--evaluation-id", {"type": int}),
         ("--author", {}), ("--body", req), S),
        ("notifications", ("--recipient", {}),
         ("--status", {"choices": ("unread", "read", "all"), "default": "unread"})),
        ("read-notification", ("--id", {"type": int, **req}), ("--recipient", {})),
        ("replay", ("--campaign", {"default": "unity-explorer-sep04-representative"})),
        ("show", C),
    )], dest="command")

def _replay_summary(campaign: str) -> dict[str, Any]:
    state = seed_representative_replay(campaign)
    latest_union = state["unions"][-1] if state["unions"] else None
    return {
        "campaign": state["campaign"]["name"],
        "lane_count": len(state["lanes"]),
        "union": (
            {k: latest_union[k] for k in ("id", "revision", "status", "content_digest")}
            if latest_union else None
        ),
        "representative_replay": state["representative_replay"],
    }

def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    init()

    def pv(who: str | None) -> dict[str, Any]:
        return _cli_provenance(args, who)

    handlers = {
        "add-gate": lambda: {"id": add_gate_spec(args.campaign, ordinal=args.ordinal, name=args.name, gate_kind=args.kind, command=args.command, required=not args.optional, actor=args.actor)},
        "add-union-gate": lambda: {"id": add_union_gate_spec(args.campaign, ordinal=args.ordinal, name=args.name, command=args.command, required=not args.optional, actor=args.actor)},
        "schedule": lambda: schedule_work_order(args.campaign, args.lane, _load_json(args.work_order), actor=args.actor, provenance=pv(args.actor), assignee=args.assignee, min_points=args.min_points, min_played=args.min_played, max_rank=args.max_rank, max_review_rounds=args.max_review_rounds),
        "start": lambda: start_lane(args.campaign, args.lane, actor=args.actor, provenance=pv(args.actor)),
        "gate": lambda: {"id": record_gate(args.campaign, args.lane, args.gate, verdict=args.verdict, actor=args.actor, provenance=pv(args.actor), output=json.loads(args.output_json))},
        "evaluate": lambda: {"id": record_evaluation(args.campaign, args.lane, reviewer=args.reviewer, role=args.role, verdict=args.verdict, blockers=args.blocker, rubric_name=args.rubric_name, rubric_digest=args.rubric_digest, provenance=pv(args.reviewer))},
        "repair": lambda: submit_repair(args.campaign, args.lane, actor=args.actor, provenance=pv(args.actor), work_order=_load_json(args.work_order) if args.work_order else None, reuse_latest=args.reuse_latest),
        "stamp": lambda: {"id": stamp_validation(args.campaign, args.lane, validated_by=args.actor, provenance=pv(args.actor))},
        "union": lambda: create_union(args.campaign, actor=args.actor, provenance=pv(args.actor), lane_keys=args.lane),
        "union-gate": lambda: {"id": record_union_gate(args.campaign, args.union_id, args.gate, verdict=args.verdict, actor=args.actor, provenance=pv(args.actor), output=json.loads(args.output_json))},
        "approve-ship": lambda: {"id": approve_ship(args.campaign, args.union_id, decision=args.decision, approver=args.approver, scope=json.loads(args.scope_json), reason=args.reason, provenance=pv(args.approver))},
        "ship": lambda: ship_union(args.campaign, args.union_id, actor=args.actor, provenance=pv(args.actor)),
        "member": lambda: add_member(args.campaign, args.user, role=args.role, notifications=not args.mute, actor=args.actor),
        "invite": lambda: create_invite(args.campaign, args.user, role=args.role, actor=args.actor, provenance=pv(args.actor), expires_hours=args.expires_hours),
        "redeem-invite": lambda: redeem_invite(args.campaign, args.token),
        "assign": lambda: {"id": assign_lane(args.campaign, args.lane, assignee=args.assignee, assigned_by=args.actor, provenance=pv(args.actor))},
        "presence": lambda: heartbeat(args.campaign, args.user, state=args.state, context=json.loads(args.context_json)),
        "comment": lambda: {"id": add_comment(args.campaign, author=args.author, body=args.body, lane_key=args.lane, evaluation_id=args.evaluation_id, provenance=pv(args.author))},
        "notifications": lambda: list_notifications(args.recipient, status=args.status),
        "read-notification": lambda: {"updated": mark_notification_read(args.id, recipient=args.recipient)},
        "replay": lambda: _replay_summary(args.campaign),
        "show": lambda: campaign_state(args.campaign),
    }
    result = handlers[args.command]() if args.command in handlers else None
    print(json.dumps({"ok": True} if result is None else result, indent=2, sort_keys=True))
    return 0

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (LookupError, ValueError, sqlite3.IntegrityError, json.JSONDecodeError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
