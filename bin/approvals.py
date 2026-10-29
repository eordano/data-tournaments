"""Approval gateway: the ONLY sanctioned path for approval/rejection Signals.

Order: identity (a caller-authenticated principal; this module only authorizes and
audits) -> authorization (principal in the approver allowlist of an ACTIVE policy row,
kind='approval'; no active policy means no approvals, fail closed) -> audit (an
approval_event row written BEFORE the Signal; append-only, UPDATE/DELETE blocked by
triggers; a failed send still leaves the row) -> delivery through an injected sender
(importable without temporalio). Agents never call this: the MCP signal_approval tool
hard-errors (spec T3). Policy rule JSON: {"approvers": [...], "scope": "release:*"};
``scope`` is a glob over temporal_workflow_id.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import sqlite3
from collections.abc import Callable
from typing import Any

from bin import dbutil
from bin.operator_identity import identity_source as _identity_source

APPROVE = "approved"
REJECT = "rejected"

class ApprovalDenied(Exception):
    """Principal missing, unknown, or not allowlisted for this workflow."""

def _ensure_identity_source_schema(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(approval_event)")}
    if "identity_source" not in columns:
        conn.execute(
            "ALTER TABLE approval_event ADD COLUMN identity_source TEXT NOT NULL "
            "DEFAULT 'legacy:unrecorded' CHECK (length(trim(identity_source)) "
            "BETWEEN 1 AND 256)"
        )

def init() -> None:
    """Add provenance to a pre-OIDC approval ledger without rewriting legacy rows."""
    with dbutil.connect() as conn:
        _ensure_identity_source_schema(conn)
        conn.commit()

def _active_approval_policies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    try:
        return conn.execute(
            "SELECT id, rule FROM policy WHERE kind='approval' AND status='active'"
        ).fetchall()
    except sqlite3.OperationalError:
        return []

def _scope_matches(workflow_id: str, scope: Any) -> bool:
    """Only ``*``/``?`` glob syntax; non-string or fnmatch-extended scopes (``[abc]``)
    deny, never widen."""
    if not isinstance(scope, str) or not scope or "[" in scope or "]" in scope:
        return False
    pattern = "^" + re.escape(scope).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return re.match(pattern, workflow_id) is not None

def _valid_approvers(approvers: Any) -> list[str]:
    """Approver list iff a list of non-empty strings, else [] (a bare string would
    substring-match: 'chan' in 'changeme')."""
    if isinstance(approvers, list) and all(
        isinstance(a, str) and a.strip() for a in approvers
    ):
        return approvers
    return []

def _authorize_in(
    conn: sqlite3.Connection, principal: str, workflow_id: str
) -> int:
    """Authorize against ``conn`` so policy and mutation can share a transaction.

    This is deliberately internal: normal callers use :func:`authorize`, while
    compound state transitions use the same write-locked snapshot for the policy,
    audit event, and state they authorize.
    """
    principal = (principal or "").strip()
    if not principal:
        raise ApprovalDenied("no authenticated principal supplied")
    policies = _active_approval_policies(conn)
    if not policies:
        raise ApprovalDenied(
            "no active approval policy exists — approvals fail closed; "
            "create one: bin/catalog.py create-policy --kind approval"
        )
    for row in policies:
        try:
            rule = json.loads(row["rule"])
        except (TypeError, ValueError):
            continue
        if not isinstance(rule, dict):
            continue
        scope = rule.get("scope", "*")
        approvers = _valid_approvers(rule.get("approvers", []))
        if _scope_matches(workflow_id, scope) and principal in approvers:
            return int(row["id"])
    raise ApprovalDenied(
        f"principal {principal!r} is not an allowlisted approver for "
        f"{workflow_id!r}"
    )


def authorize(principal: str, workflow_id: str) -> int:
    """Matching policy id or ApprovalDenied; malformed policy rows never grant and never
    crash."""
    with dbutil.connect() as conn:
        return _authorize_in(conn, principal, workflow_id)


def _record_event_in(
    conn: sqlite3.Connection,
    *,
    workflow_id: str,
    decision: str,
    approver: str,
    reason: str,
    policy_id: int | None,
    identity_source: str = "legacy:unrecorded",
) -> int:
    """Append one audit row without committing the caller's transaction."""
    if decision not in (APPROVE, REJECT):
        raise ValueError(f"decision must be {APPROVE!r} or {REJECT!r}")
    source = _identity_source(identity_source)
    _ensure_identity_source_schema(conn)
    cur = conn.execute(
        "INSERT INTO approval_event(temporal_workflow_id, decision, "
        "approver, identity_source, reason, policy_id) VALUES (?, ?, ?, ?, ?, ?)",
        (workflow_id, decision, approver, source, reason, policy_id),
    )
    return int(cur.lastrowid)


def record_event(
    *,
    workflow_id: str,
    decision: str,
    approver: str,
    reason: str,
    policy_id: int | None,
    identity_source: str = "legacy:unrecorded",
) -> int:
    """Append the audit row. Returns row id."""
    with dbutil.connect() as conn:
        event_id = _record_event_in(
            conn,
            workflow_id=workflow_id,
            decision=decision,
            approver=approver,
            reason=reason,
            policy_id=policy_id,
            identity_source=identity_source,
        )
        conn.commit()
        return event_id


def list_events(workflow_id: str) -> list[dict[str, Any]]:
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM approval_event WHERE temporal_workflow_id=? ORDER BY id",
            (workflow_id,),
        ).fetchall()
        return [dict(r) for r in rows]

def submit_decision(
    *,
    workflow_id: str,
    approved: bool,
    principal: str,
    reason: str = "",
    identity_source: str = "legacy:unrecorded",
    signal_sender: Callable[[str, bool, str, str], None] | None = None,
) -> dict[str, Any]:
    """Authorize -> audit -> deliver via ``signal_sender(workflow_id, approved, approver,
    reason)``; audit is written before delivery."""
    policy_id = authorize(principal, workflow_id)
    decision = APPROVE if approved else REJECT
    event_id = record_event(
        workflow_id=workflow_id,
        decision=decision,
        approver=principal,
        reason=reason,
        policy_id=policy_id,
        identity_source=identity_source,
    )
    if signal_sender is None:
        from bin.release_workflow.client import send_approval

        signal_sender = send_approval
    outcome = signal_sender(workflow_id, approved, principal, reason)
    if inspect.iscoroutine(outcome):
        asyncio.run(outcome)
    return {"event_id": event_id, "decision": decision, "policy_id": policy_id}
