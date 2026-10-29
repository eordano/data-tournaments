"""Atomic, append-only projection of one exact release run onto its fix branch.

A completion is accepted only for the latest ship generation, the exact Temporal
execution bound at launch, and the branch head that was shipped.
The evidence row and mutable branch projection commit in one SQLite transaction.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import ExitStack

from bin import dbutil, deployment_receipts, fix_branches, ship_state

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_SCHEMA_VERSION = 3
_TERMINAL_PROJECTION = {
    "done": "shipped",
    "rolled-back": "rolled-back",
    "failed": "failed",
    "canceled": "failed",
}

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS fix_branch_ship_completion_event (
      id                         INTEGER PRIMARY KEY AUTOINCREMENT,
      ship_id                    INTEGER NOT NULL UNIQUE REFERENCES fix_branch_ship(id),
      workflow_run_id            INTEGER NOT NULL UNIQUE REFERENCES workflow_run(id),
      workflow_id                TEXT NOT NULL CHECK(length(trim(workflow_id)) BETWEEN 1 AND 1024),
      tested_sha                 TEXT NOT NULL CHECK(
                                   length(tested_sha)=40 AND tested_sha=lower(tested_sha) AND
                                   tested_sha NOT GLOB '*[^0-9a-f]*'),
      workflow_status            TEXT NOT NULL CHECK(
                                   workflow_status IN ('done','rolled-back','failed','canceled')),
      branch_status              TEXT NOT NULL CHECK(
                                   branch_status IN ('shipped','rolled-back','failed')),
      repo_key                   TEXT CHECK(
                                   repo_key IS NULL OR (
                                     length(trim(repo_key)) BETWEEN 3 AND 256 AND
                                     repo_key GLOB '*/*')),
      commit_sha                 TEXT CHECK(
                                   commit_sha IS NULL OR (
                                     length(commit_sha)=40 AND commit_sha=lower(commit_sha) AND
                                     commit_sha NOT GLOB '*[^0-9a-f]*')),
      artifact_digest            TEXT CHECK(
                                   artifact_digest IS NULL OR (
                                     length(artifact_digest)=64 AND
                                     artifact_digest=lower(artifact_digest) AND
                                     artifact_digest NOT GLOB '*[^0-9a-f]*')),
      deployment_receipt_digest TEXT CHECK(
                                   deployment_receipt_digest IS NULL OR (
                                     length(deployment_receipt_digest)=64 AND
                                     deployment_receipt_digest=lower(deployment_receipt_digest) AND
                                     deployment_receipt_digest NOT GLOB '*[^0-9a-f]*')),
      actor                      TEXT NOT NULL CHECK(length(trim(actor)) BETWEEN 1 AND 256),
      identity_source            TEXT NOT NULL CHECK(
                                   length(trim(identity_source)) BETWEEN 1 AND 256),
      created_at                 TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_completion_exact
      BEFORE INSERT ON fix_branch_ship_completion_event
      WHEN NOT EXISTS (
        SELECT 1
        FROM fix_branch_ship ship
        JOIN fix_branch_ship_request request ON request.ship_id=ship.id
        JOIN fix_branch branch ON branch.id=ship.fix_branch_id
        JOIN workflow_run run ON run.id=NEW.workflow_run_id
        JOIN fix_branch_ship_launch_event launch ON launch.ship_id=ship.id
        LEFT JOIN release_deployment_receipt receipt
          ON receipt.workflow_id=launch.workflow_id
         AND receipt.temporal_run_id=launch.temporal_run_id
        WHERE ship.id=NEW.ship_id
          AND ship.id=(SELECT MAX(current.id) FROM fix_branch_ship current
                       WHERE current.fix_branch_id=ship.fix_branch_id)
          AND ship.workflow_id=NEW.workflow_id
          AND ship.tested_sha=NEW.tested_sha
          AND branch.status='shipping'
          AND branch.head_sha=NEW.tested_sha
          AND launch.id=(SELECT MAX(current_launch.id)
                         FROM fix_branch_ship_launch_event current_launch
                         WHERE current_launch.ship_id=ship.id)
          AND launch.state='launched'
          AND launch.workflow_id=NEW.workflow_id
          AND run.temporal_workflow_id=launch.workflow_id
          AND run.temporal_run_id=launch.temporal_run_id
          AND run.status=NEW.workflow_status
          AND (
            (run.status='done'
              AND NEW.branch_status='shipped'
              AND receipt.id IS NOT NULL
              AND request.repo=NEW.repo_key
              AND receipt.repo_key=NEW.repo_key
              AND receipt.commit_sha=NEW.commit_sha
              AND receipt.commit_sha=NEW.tested_sha
              AND receipt.artifact_digest=NEW.artifact_digest
              AND receipt.receipt_digest=NEW.deployment_receipt_digest
              AND json_valid(run.detail)
              AND json_extract(run.detail,'$.repo_key')=receipt.repo_key
              AND json_extract(run.detail,'$.commit_sha')=receipt.commit_sha
              AND json_extract(run.detail,'$.artifact_digest')=receipt.artifact_digest
              AND json_extract(run.detail,'$.release_mode')='production'
              AND json_extract(
                    run.detail,'$.deployment_receipt.workflow_id'
                  )=receipt.workflow_id
              AND json_extract(
                    run.detail,'$.deployment_receipt.temporal_run_id'
                  )=receipt.temporal_run_id
              AND json_extract(
                    run.detail,'$.deployment_receipt.repo_key'
                  )=receipt.repo_key
              AND json_extract(
                    run.detail,'$.deployment_receipt.commit_sha'
                  )=receipt.commit_sha
              AND json_extract(
                    run.detail,'$.deployment_receipt.artifact_digest'
                  )=receipt.artifact_digest
              AND json_extract(
                    run.detail,'$.deployment_receipt.deployment_ref'
                  )=receipt.deployment_ref
              AND json_extract(
                    run.detail,'$.deployment_receipt.provider_receipt_digest'
                  )=receipt.provider_receipt_digest
              AND json_extract(
                    run.detail,'$.deployment_receipt.verified_by'
                  )=receipt.verified_by
              AND json_extract(
                    run.detail,'$.deployment_receipt.verification_source'
                  )=receipt.verification_source
              AND json_extract(
                    run.detail,'$.deployment_receipt.receipt_digest'
                  )=receipt.receipt_digest)
            OR (run.status='rolled-back'
              AND NEW.branch_status='rolled-back'
              AND NEW.repo_key IS NULL AND NEW.commit_sha IS NULL
              AND NEW.artifact_digest IS NULL
              AND NEW.deployment_receipt_digest IS NULL)
            OR (run.status IN ('failed','canceled')
              AND NEW.branch_status='failed'
              AND NEW.repo_key IS NULL AND NEW.commit_sha IS NULL
              AND NEW.artifact_digest IS NULL
              AND NEW.deployment_receipt_digest IS NULL)
          )
      )
      BEGIN SELECT RAISE(ABORT,
        'ship completion does not match the current launched run and receipt'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_completion_bounded
      BEFORE INSERT ON fix_branch_ship_completion_event
      WHEN instr(NEW.workflow_id,char(0)) OR instr(NEW.actor,char(0))
        OR instr(NEW.identity_source,char(0)) OR length(NEW.workflow_id)>1024
        OR length(NEW.actor)>256 OR length(NEW.identity_source)>256
        OR instr(coalesce(NEW.repo_key,''),char(0))
      BEGIN SELECT RAISE(ABORT,
        'ship completion identity exceeds its bounds'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_completion_immutable
      BEFORE UPDATE ON fix_branch_ship_completion_event
      BEGIN SELECT RAISE(ABORT, 'ship completion events are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_completion_no_delete
      BEFORE DELETE ON fix_branch_ship_completion_event
      BEGIN SELECT RAISE(ABORT, 'ship completion events are append-only'); END
    """,
)

_V3_COLUMNS = (
    ("repo_key", "ALTER TABLE fix_branch_ship_completion_event ADD COLUMN "
                 "repo_key TEXT CHECK(repo_key IS NULL OR ("
                 "length(trim(repo_key)) BETWEEN 3 AND 256 AND repo_key GLOB '*/*'))"),
    ("commit_sha", "ALTER TABLE fix_branch_ship_completion_event ADD COLUMN "
                   "commit_sha TEXT CHECK(commit_sha IS NULL OR ("
                   "length(commit_sha)=40 AND commit_sha=lower(commit_sha) AND "
                   "commit_sha NOT GLOB '*[^0-9a-f]*'))"),
    ("artifact_digest", "ALTER TABLE fix_branch_ship_completion_event ADD COLUMN "
                        "artifact_digest TEXT CHECK(artifact_digest IS NULL OR ("
                        "length(artifact_digest)=64 AND "
                        "artifact_digest=lower(artifact_digest) AND "
                        "artifact_digest NOT GLOB '*[^0-9a-f]*'))"),
    ("deployment_receipt_digest",
     "ALTER TABLE fix_branch_ship_completion_event ADD COLUMN "
     "deployment_receipt_digest TEXT CHECK("
     "deployment_receipt_digest IS NULL OR ("
     "length(deployment_receipt_digest)=64 AND "
     "deployment_receipt_digest=lower(deployment_receipt_digest) AND "
     "deployment_receipt_digest NOT GLOB '*[^0-9a-f]*'))"),
)

_INVALIDATION_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS fix_branch_ship_invalidation_event (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      ship_id         INTEGER NOT NULL UNIQUE REFERENCES fix_branch_ship(id),
      tested_sha      TEXT NOT NULL CHECK(
                        length(tested_sha)=40 AND tested_sha=lower(tested_sha) AND
                        tested_sha NOT GLOB '*[^0-9a-f]*'),
      observed_sha    TEXT NOT NULL CHECK(
                        length(observed_sha)=40 AND
                        observed_sha=lower(observed_sha) AND
                        observed_sha NOT GLOB '*[^0-9a-f]*'),
      reason          TEXT NOT NULL CHECK(reason='head-advanced'),
      actor           TEXT NOT NULL CHECK(length(trim(actor)) BETWEEN 1 AND 256),
      identity_source TEXT NOT NULL CHECK(
                        length(trim(identity_source)) BETWEEN 1 AND 256),
      created_at      TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_invalidation_exact
      BEFORE INSERT ON fix_branch_ship_invalidation_event
      WHEN NOT EXISTS (
        SELECT 1 FROM fix_branch_ship ship
        JOIN fix_branch branch ON branch.id=ship.fix_branch_id
        WHERE ship.id=NEW.ship_id
          AND ship.id=(SELECT MAX(current.id) FROM fix_branch_ship current
                       WHERE current.fix_branch_id=ship.fix_branch_id)
          AND ship.tested_sha=NEW.tested_sha
          AND branch.head_sha=NEW.observed_sha
          AND branch.status IN ('shipping','stale')
          AND NEW.tested_sha<>NEW.observed_sha
      )
      BEGIN SELECT RAISE(ABORT,
        'ship invalidation does not match the current advanced head'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_invalidation_bounded
      BEFORE INSERT ON fix_branch_ship_invalidation_event
      WHEN instr(NEW.actor,char(0)) OR instr(NEW.identity_source,char(0))
        OR length(NEW.actor)>256 OR length(NEW.identity_source)>256
      BEGIN SELECT RAISE(ABORT,
        'ship invalidation identity exceeds its bounds'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_invalidation_immutable
      BEFORE UPDATE ON fix_branch_ship_invalidation_event
      BEGIN SELECT RAISE(ABORT, 'ship invalidation events are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_invalidation_no_delete
      BEFORE DELETE ON fix_branch_ship_invalidation_event
      BEGIN SELECT RAISE(ABORT, 'ship invalidation events are append-only'); END
    """,
)


class CompletionRefused(Exception):
    def __init__(self, reason: str, detail: str):
        self.reason = reason
        self.detail = detail
        super().__init__(f"[{reason}] {detail}")


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM fix_branch_ship_completion_schema_version"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row["version"]) if row is not None else 0


def _ensure_schema(conn: sqlite3.Connection, *, before_version_write=None) -> None:
    current = _schema_version(conn)
    if current == _SCHEMA_VERSION:
        return
    if current > _SCHEMA_VERSION:
        raise RuntimeError("ship completion schema is newer than this program")
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        current = _schema_version(conn)
        if current == _SCHEMA_VERSION:
            if owns_transaction:
                conn.commit()
            return
        if current not in (0, 1, 2):
            raise RuntimeError(f"unsupported ship completion schema version {current}")
        if current == 0:
            conn.execute(
                "CREATE TABLE fix_branch_ship_completion_schema_version ("
                "version INTEGER PRIMARY KEY CHECK(version > 0),"
                "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )
            for statement in _SCHEMA_STATEMENTS + _INVALIDATION_SCHEMA_STATEMENTS:
                conn.execute(statement)
        else:
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_completion_event)"
                )
            }
            for name, statement in _V3_COLUMNS:
                if name not in columns:
                    conn.execute(statement)
            conn.execute("DROP TRIGGER IF EXISTS fix_branch_ship_completion_exact")
            conn.execute(_SCHEMA_STATEMENTS[1])
        if before_version_write is not None:
            before_version_write(conn)
        if current == 0:
            conn.execute(
                "INSERT INTO fix_branch_ship_completion_schema_version(version) VALUES (?)",
                (_SCHEMA_VERSION,),
            )
        else:
            conn.execute(
                "UPDATE fix_branch_ship_completion_schema_version SET version=?,"
                "applied_at=datetime('now') WHERE version=?",
                (_SCHEMA_VERSION, current),
            )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()

def init() -> None:
    ship_state.init()
    deployment_receipts.init()
    with dbutil.connect() as conn:
        _ensure_schema(conn)


def _bounded_identity(value: str, label: str) -> str:
    value = str(value or "").strip()
    if not value or "\x00" in value or len(value) > 256:
        raise ValueError(f"{label} must be a non-empty bounded string without NUL")
    return value


def project_completion(
    fix_branch_id: int,
    *,
    expected_head: str,
    actor: str,
    identity_source: str,
    before_projection=None,
) -> dict:
    """Atomically append exact run evidence and project the branch terminal state."""
    if not _SHA_RE.fullmatch(expected_head or ""):
        raise ValueError("expected_head must be a 40-character lowercase commit SHA")
    actor = _bounded_identity(actor, "completion actor")
    identity_source = _bounded_identity(identity_source, "completion identity_source")
    init()
    with dbutil.connect(immediate=True) as conn, ExitStack() as locks:
        branch = conn.execute(
            "SELECT * FROM fix_branch WHERE id=?", (fix_branch_id,)
        ).fetchone()
        if branch is None:
            raise LookupError(f"no fix_branch with id {fix_branch_id}")
        locks.enter_context(fix_branches.branch_ref_lock(branch["repo_path"]))
        branch = fix_branches._refresh_head_in_transaction(conn, fix_branch_id)
        branch_ref = f"refs/heads/{branch['branch_name']}"
        ship = conn.execute(
            "SELECT * FROM fix_branch_ship WHERE fix_branch_id=? ORDER BY id DESC LIMIT 1",
            (fix_branch_id,),
        ).fetchone()
        if ship is None:
            return {
                "error": f"fix_branch {fix_branch_id} has no ship record — nothing to sync",
                "fix_branch_id": fix_branch_id,
                "changed": False,
            }
        if branch["head_sha"] != expected_head or ship["tested_sha"] != expected_head:
            invalidation = conn.execute(
                "SELECT * FROM fix_branch_ship_invalidation_event WHERE ship_id=?",
                (ship["id"],),
            ).fetchone()
            if invalidation is None and branch["status"] in ("shipping", "stale"):
                conn.execute(
                    "INSERT INTO fix_branch_ship_invalidation_event("
                    "ship_id,tested_sha,observed_sha,reason,actor,identity_source) "
                    "VALUES (?,?,?,'head-advanced',?,?)",
                    (
                        ship["id"],
                        ship["tested_sha"],
                        branch["head_sha"],
                        actor,
                        identity_source,
                    ),
                )
                conn.execute(
                    "UPDATE fix_branch SET status='stale',updated_at=datetime('now') "
                    "WHERE id=? AND status='shipping' AND head_sha=?",
                    (fix_branch_id, branch["head_sha"]),
                )
                if (
                    fix_branches._resolve_sha(branch["repo_path"], branch_ref)
                    != branch["head_sha"]
                ):
                    raise CompletionRefused(
                        "stale",
                        "branch moved during completion invalidation",
                    )
                conn.commit()
            raise CompletionRefused(
                "stale", "branch head changed after this ship was launched"
            )
        existing = conn.execute(
            "SELECT * FROM fix_branch_ship_completion_event WHERE ship_id=?",
            (ship["id"],),
        ).fetchone()
        if existing is not None:
            if branch["status"] != existing["branch_status"]:
                raise RuntimeError(
                    "branch projection disagrees with completion evidence"
                )
            return {
                "fix_branch_id": fix_branch_id,
                "ship_id": int(ship["id"]),
                "workflow_id": existing["workflow_id"],
                "workflow_run_id": int(existing["workflow_run_id"]),
                "workflow_status": existing["workflow_status"],
                "fix_branch_status": existing["branch_status"],
                "repo_key": existing["repo_key"],
                "commit_sha": existing["commit_sha"],
                "artifact_digest": existing["artifact_digest"],
                "deployment_receipt_digest": existing[
                    "deployment_receipt_digest"
                ],
                "changed": False,
            }
        if branch["status"] != "shipping":
            raise CompletionRefused(
                "not-shipping",
                f"fix_branch {fix_branch_id} is {branch['status']!r}, not shipping",
            )
        launch = conn.execute(
            "SELECT * FROM fix_branch_ship_launch_event WHERE ship_id=? "
            "ORDER BY id DESC LIMIT 1",
            (ship["id"],),
        ).fetchone()
        if (
            launch is None
            or launch["state"] != "launched"
            or launch["workflow_id"] != ship["workflow_id"]
            or not launch["temporal_run_id"]
        ):
            return {
                "error": f"ship {ship['id']} has no successful launch event "
                "with an exact Temporal execution binding",
                "fix_branch_id": fix_branch_id,
                "workflow_id": ship["workflow_id"],
                "changed": False,
            }
        run = conn.execute(
            "SELECT * FROM workflow_run WHERE temporal_workflow_id=? "
            "AND temporal_run_id=?",
            (ship["workflow_id"], launch["temporal_run_id"]),
        ).fetchone()
        if run is None:
            return {
                "error": f"no workflow_run row for exact execution "
                f"{ship['workflow_id']!r}/{launch['temporal_run_id']!r} "
                f"(fix_branch {fix_branch_id}) — nothing changed",
                "fix_branch_id": fix_branch_id,
                "workflow_id": ship["workflow_id"],
                "changed": False,
            }
        workflow_status = str(run["status"])
        branch_status = _TERMINAL_PROJECTION.get(workflow_status)
        if branch_status is None:
            return {
                "fix_branch_id": fix_branch_id,
                "ship_id": int(ship["id"]),
                "workflow_id": ship["workflow_id"],
                "workflow_run_id": int(run["id"]),
                "workflow_status": workflow_status,
                "fix_branch_status": branch["status"],
                "changed": False,
            }

        receipt_values: tuple[str | None, ...] = (None, None, None, None)
        if workflow_status == "done":
            receipt = conn.execute(
                "SELECT * FROM release_deployment_receipt "
                "WHERE workflow_id=? AND temporal_run_id=?",
                (ship["workflow_id"], launch["temporal_run_id"]),
            ).fetchone()
            request = conn.execute(
                "SELECT repo FROM fix_branch_ship_request WHERE ship_id=?",
                (ship["id"],),
            ).fetchone()
            try:
                run_detail = json.loads(run["detail"])
            except (TypeError, json.JSONDecodeError):
                run_detail = {}
            projected_receipt = run_detail.get("deployment_receipt")
            exact = (
                receipt is not None
                and request is not None
                and isinstance(projected_receipt, dict)
                and request["repo"] == receipt["repo_key"]
                and ship["tested_sha"] == receipt["commit_sha"]
                and run_detail.get("repo_key") == receipt["repo_key"]
                and run_detail.get("commit_sha") == receipt["commit_sha"]
                and run_detail.get("artifact_digest") == receipt["artifact_digest"]
                and run_detail.get("release_mode") == "production"
                and projected_receipt.get("workflow_id") == receipt["workflow_id"]
                and projected_receipt.get("temporal_run_id")
                    == receipt["temporal_run_id"]
                and projected_receipt.get("repo_key") == receipt["repo_key"]
                and projected_receipt.get("commit_sha") == receipt["commit_sha"]
                and projected_receipt.get("artifact_digest")
                    == receipt["artifact_digest"]
                and projected_receipt.get("deployment_ref")
                    == receipt["deployment_ref"]
                and projected_receipt.get("provider_receipt_digest")
                    == receipt["provider_receipt_digest"]
                and projected_receipt.get("verified_by") == receipt["verified_by"]
                and projected_receipt.get("verification_source")
                    == receipt["verification_source"]
                and projected_receipt.get("receipt_digest")
                    == receipt["receipt_digest"]
            )
            if not exact:
                return {
                    "error": "done run lacks an exact independently verified "
                    "deployment receipt",
                    "fix_branch_id": fix_branch_id,
                    "ship_id": int(ship["id"]),
                    "workflow_id": ship["workflow_id"],
                    "workflow_run_id": int(run["id"]),
                    "workflow_status": workflow_status,
                    "fix_branch_status": branch["status"],
                    "changed": False,
                }
            receipt_values = (
                receipt["repo_key"],
                receipt["commit_sha"],
                receipt["artifact_digest"],
                receipt["receipt_digest"],
            )

        cur = conn.execute(
            "INSERT INTO fix_branch_ship_completion_event("
            "ship_id,workflow_run_id,workflow_id,tested_sha,workflow_status,"
            "branch_status,repo_key,commit_sha,artifact_digest,"
            "deployment_receipt_digest,actor,identity_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ship["id"],
                run["id"],
                ship["workflow_id"],
                ship["tested_sha"],
                workflow_status,
                branch_status,
                *receipt_values,
                actor,
                identity_source,
            ),
        )
        if before_projection is not None:
            before_projection(conn)
        changed = conn.execute(
            "UPDATE fix_branch SET status=?,updated_at=datetime('now') "
            "WHERE id=? AND status='shipping' AND head_sha=?",
            (branch_status, fix_branch_id, expected_head),
        )
        if changed.rowcount != 1:
            raise RuntimeError("branch changed while completion was recorded")
        if fix_branches._resolve_sha(branch["repo_path"], branch_ref) != expected_head:
            raise CompletionRefused(
                "stale",
                "branch moved during completion; evidence and status rolled back",
            )
        conn.commit()
        return {
            "completion_event_id": int(cur.lastrowid),
            "fix_branch_id": fix_branch_id,
            "ship_id": int(ship["id"]),
            "workflow_id": ship["workflow_id"],
            "workflow_run_id": int(run["id"]),
            "workflow_status": workflow_status,
            "fix_branch_status": branch_status,
            "repo_key": receipt_values[0],
            "commit_sha": receipt_values[1],
            "artifact_digest": receipt_values[2],
            "deployment_receipt_digest": receipt_values[3],
            "changed": True,
        }


def completion_history(fix_branch_id: int) -> list[dict]:
    init()
    with dbutil.connect(readonly=True) as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT event.* FROM fix_branch_ship_completion_event event "
                "JOIN fix_branch_ship ship ON ship.id=event.ship_id "
                "WHERE ship.fix_branch_id=? ORDER BY event.id",
                (fix_branch_id,),
            ).fetchall()
        ]


def invalidation_history(fix_branch_id: int) -> list[dict]:
    init()
    with dbutil.connect(readonly=True) as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT event.* FROM fix_branch_ship_invalidation_event event "
                "JOIN fix_branch_ship ship ON ship.id=event.ship_id "
                "WHERE ship.fix_branch_id=? ORDER BY event.id",
                (fix_branch_id,),
            ).fetchall()
        ]
