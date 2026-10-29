#!/usr/bin/env python3
"""Developer-opinion learning loop persistence (docs/reviews/bugsweep-product-model.md §4.3).

ReviewRuleProposal (mutable, mined from review comments; attribution, observed B/N
class, >=2 verbatim evidence quotes, exceptions, conflicts, dissent) -> human-gated
promotion -> versioned ReviewRule. Lifecycle: draft -> evaluated -> versioned
(terminal); draft/evaluated -> rejected (terminal). Evaluation is EVIDENCE, never
approval. promote() is the ONLY writer of review_rule: bin.approvals.authorize
(fail-closed RBAC), approval_event audit row, then rule_text/evidence/attribution/
dissent frozen into an append-only UNIQUE(name, version) row; old versions remain
(rollback = repoint). Nothing auto-promotes.

CLI: review_rules.py init | create-proposal --from-json FILE | list [--status S]
[--category C] | promote --id N --principal P --name NAME [--supersedes S] | history
--name NAME
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil
from bin.catalog import init
from bin.cliutil import subcommands

STATUSES = ("draft", "evaluated", "approved", "versioned", "rejected")
TERMINAL_STATUSES = ("versioned", "rejected")
BLOCKING_CLASSES = ("B", "N", "mixed")

_JSON_FIELDS = (
    "sub_forms",
    "top_enforcers",
    "evidence",
    "exceptions",
    "conflicts_with",
    "dissent",
    "mechanization",
    "application_targets",
)
_RULE_JSON_FIELDS = ("evidence", "attribution", "dissent")

def create_proposal(
    *,
    category: str,
    rule_text: str,
    evidence: list[dict],
    sub_forms: list | None = None,
    approx_frequency: int = 0,
    window: str = "",
    blocking_class: str = "N",
    written_status: str = "unwritten",
    doc_pointer: str = "",
    top_enforcers: list | None = None,
    exceptions: list | None = None,
    conflicts_with: list | None = None,
    dissent: list | None = None,
    mechanization: dict | None = None,
    application_targets: list | None = None,
) -> int:
    """Draft proposal; REQUIRES >=2 evidence quotes."""
    if not category:
        raise ValueError("category is required")
    if not rule_text:
        raise ValueError("rule_text is required")
    if blocking_class not in BLOCKING_CLASSES:
        raise ValueError(
            f"blocking_class must be one of {BLOCKING_CLASSES}, got {blocking_class!r}"
        )
    if not isinstance(evidence, list) or len(evidence) < 2:
        raise ValueError(
            "a proposal requires >=2 evidence quotes — "
            "the rule is only as strong as its evidence"
        )
    with dbutil.connect() as conn:
        cur = conn.execute(
            "INSERT INTO review_rule_proposal(category, rule_text, sub_forms, "
            "approx_frequency, window, blocking_class, written_status, "
            "doc_pointer, top_enforcers, evidence, exceptions, conflicts_with, "
            "dissent, mechanization, application_targets) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                category,
                rule_text,
                json.dumps(sub_forms or []),
                int(approx_frequency),
                window,
                blocking_class,
                written_status,
                doc_pointer,
                json.dumps(top_enforcers or []),
                json.dumps(evidence),
                json.dumps(exceptions or []),
                json.dumps(conflicts_with or []),
                json.dumps(dissent or []),
                json.dumps(mechanization or {}),
                json.dumps(application_targets or []),
            ),
        )
        conn.commit()
        return cur.lastrowid

def get_proposal(proposal_id: int) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM review_rule_proposal WHERE id=?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise LookupError(f"no review_rule_proposal with id {proposal_id}")
        return dbutil.row_to_dict(row, _JSON_FIELDS)

def list_proposals(
    *, status: str | None = None, category: str | None = None
) -> list[dict]:
    q = "SELECT * FROM review_rule_proposal WHERE 1=1"
    args: tuple = ()
    if status is not None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}; expected one of {STATUSES}")
        q += " AND status=?"
        args += (status,)
    if category is not None:
        q += " AND category=?"
        args += (category,)
    q += " ORDER BY id"
    with dbutil.connect() as conn:
        rows = conn.execute(q, args).fetchall()
        return [dbutil.row_to_dict(r, _JSON_FIELDS) for r in rows]

def _proposal_status(conn: sqlite3.Connection, proposal_id: int) -> str:
    row = conn.execute(
        "SELECT status FROM review_rule_proposal WHERE id=?", (proposal_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no review_rule_proposal with id {proposal_id}")
    return row["status"]

def record_evaluation(proposal_id: int, *, evaluated_by: str, result: str) -> None:
    """draft -> evaluated (attaches back-test ref + result, cannot promote); any other
    source state is an error."""
    if not evaluated_by:
        raise ValueError("evaluated_by is required (judge run / back-test reference)")
    with dbutil.connect() as conn:
        status = _proposal_status(conn, proposal_id)
        if status != "draft":
            raise ValueError(f"record_evaluation requires status 'draft', got {status!r}")
        conn.execute(
            "UPDATE review_rule_proposal SET status='evaluated', evaluated_by=?, "
            "evaluation_result=?, updated_at=datetime('now') WHERE id=?",
            (evaluated_by, result, proposal_id),
        )
        conn.commit()

def reject(proposal_id: int, *, reason: str) -> None:
    """Sticky terminal; already-terminal is a silent no-op."""
    if not reason:
        raise ValueError("a rejection requires a reason")
    with dbutil.connect() as conn:
        if _proposal_status(conn, proposal_id) in TERMINAL_STATUSES:
            return
        conn.execute(
            "UPDATE review_rule_proposal SET status='rejected', "
            "evaluation_result=?, updated_at=datetime('now') WHERE id=?",
            (reason, proposal_id),
        )
        conn.commit()

def promote(
    proposal_id: int,
    *,
    principal: str,
    name: str,
    version: int | None = None,
    supersedes: str | None = None,
) -> dict:
    """EVALUATED proposal -> immutable versioned rule: authorize(principal, 'rule:<name>')
    (ApprovalDenied propagates), approval_event with workflow_id 'rule:<name>:v<version>',
    freeze rule_text/evidence/attribution/dissent, mark the proposal 'versioned'. Draft or
    terminal proposals raise; version defaults to latest(name)+1."""
    from bin import approvals

    if not name:
        raise ValueError("name is required")
    prop = get_proposal(proposal_id)
    if prop["status"] != "evaluated":
        raise ValueError(
            "promote requires status 'evaluated' (evaluation is evidence, "
            f"and it must exist before approval), got {prop['status']!r}"
        )

    policy_id = approvals.authorize(principal, f"rule:{name}")

    with dbutil.connect() as conn:
        if version is None:
            row = conn.execute(
                "SELECT MAX(version) AS v FROM review_rule WHERE name=?", (name,)
            ).fetchone()
            version = (row["v"] or 0) + 1
        version = int(version)

    workflow_id = f"rule:{name}:v{version}"
    event_id = approvals.record_event(
        workflow_id=workflow_id,
        decision=approvals.APPROVE,
        approver=principal,
        reason=f"promote review_rule_proposal {proposal_id} -> {name} v{version}",
        policy_id=policy_id,
    )

    with dbutil.connect() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO review_rule(name, version, category, rule_text, "
                "evidence, attribution, dissent, proposal_id, approved_by, "
                "approval_event_id, supersedes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    version,
                    prop["category"],
                    prop["rule_text"],
                    json.dumps(prop["evidence"]),
                    json.dumps(prop["top_enforcers"]),
                    json.dumps(prop["dissent"]),
                    proposal_id,
                    principal,
                    event_id,
                    supersedes,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"review_rule {name!r} v{version} already exists")
        conn.execute(
            "UPDATE review_rule_proposal SET status='versioned', "
            "updated_at=datetime('now') WHERE id=?",
            (proposal_id,),
        )
        conn.commit()
        rule_id = cur.lastrowid
    return {
        "rule_id": rule_id,
        "name": name,
        "version": version,
        "approval_event_id": event_id,
        "policy_id": policy_id,
    }

def get_rule(name: str, version: int) -> dict:
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM review_rule WHERE name=? AND version=?", (name, version)
        ).fetchone()
        if row is None:
            raise LookupError(f"no review_rule {name!r} v{version}")
        return dbutil.row_to_dict(row, _RULE_JSON_FIELDS)

def active_rules() -> list[dict]:
    """Latest version per name (old versions remain; rollback = repoint)."""
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT r.* FROM review_rule r JOIN ("
            "  SELECT name, MAX(version) AS v FROM review_rule GROUP BY name"
            ") latest ON r.name = latest.name AND r.version = latest.v "
            "ORDER BY r.name"
        ).fetchall()
        return [dbutil.row_to_dict(r, _RULE_JSON_FIELDS) for r in rows]

def rule_history(name: str) -> list[dict]:
    """All versions of a rule, oldest first (the supersedes chain)."""
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM review_rule WHERE name=? ORDER BY version", (name,)
        ).fetchall()
        if not rows:
            raise LookupError(f"no review_rule named {name!r}")
        return [dbutil.row_to_dict(r, _RULE_JSON_FIELDS) for r in rows]

def main(argv: list[str] | None = None) -> int:
    p = subcommands(__doc__.splitlines()[0], [
        ("init", (), "apply the shared schema (idempotent)"),
        ("create-proposal", [("--from-json", {
            "required": True,
            "help": "path to a JSON file with the proposal fields (§4.3 shape)"})]),
        ("list", [("--status", {"choices": STATUSES}), ("--category", {})]),
        ("promote", [("--id", {"type": int, "required": True}), "--principal", "--name",
                     ("--version", {"type": int}), ("--supersedes", {})]),
        ("history", ["--name"]),
    ], prog="review_rules.py")
    args = p.parse_args(argv)
    cmd = args.cmd

    if cmd == "init":
        init()
        print(f"schema applied at {dbutil.db_path()}")
    elif cmd == "create-proposal":
        fields = json.loads(Path(args.from_json).read_text())
        dbutil.print_json({"id": create_proposal(**fields)})
    elif cmd == "list":
        dbutil.print_json(list_proposals(status=args.status, category=args.category))
    elif cmd == "promote":
        dbutil.print_json(
            promote(
                args.id,
                principal=args.principal,
                name=args.name,
                version=args.version,
                supersedes=args.supersedes,
            )
        )
    elif cmd == "history":
        dbutil.print_json(rule_history(args.name))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
