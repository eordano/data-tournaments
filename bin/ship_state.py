"""Crash-consistent release-launch claims for :mod:`bin.branch_ship`.

SQLite owns the decision to launch before any external call. A per-branch
kernel lock prevents concurrent callers from starting the same claim, while a
deterministic Temporal workflow id makes the unavoidable crash-after-start
ambiguity safe to retry. Every launch attempt is append-only.
"""
from __future__ import annotations

import fcntl
import json
import math
import re
import sqlite3
import uuid
from contextlib import contextmanager

from bin import dbutil
from bin.release_workflow.models import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_WINDOW_SECONDS,
    DEFAULT_RELEASE_TASK_QUEUE,
    RELEASE_LAUNCH_CONTRACT_VERSION,
    workflow_id_for,
)


_SHA_RE = re.compile(r"[0-9a-f]{40}")
_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
MAX_EVENT_DETAIL = 16_384

_SCHEMA_COMPONENT = "ship-launch"
_SCHEMA_VERSION = 4
_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS fix_branch_ship_request (
      ship_id                  INTEGER PRIMARY KEY REFERENCES fix_branch_ship(id),
      repo                     TEXT NOT NULL CHECK (
                                 length(trim(repo)) BETWEEN 1 AND 512),
      project                  TEXT NOT NULL DEFAULT '' CHECK (
                                 length(project) <= 256),
      domain                   TEXT NOT NULL DEFAULT '' CHECK (
                                 length(domain) <= 256),
      requested_by             TEXT NOT NULL CHECK (
                                 length(trim(requested_by)) BETWEEN 1 AND 256),
      launch_generation        TEXT NOT NULL UNIQUE CHECK (
                                 length(launch_generation)=32 AND
                                 launch_generation=lower(launch_generation) AND
                                 launch_generation NOT GLOB '*[^0-9a-f]*'),
      approval_timeout_seconds REAL NOT NULL CHECK (
                                 approval_timeout_seconds > 0 AND
                                 approval_timeout_seconds <= 31536000),
      monitor_window_seconds   REAL NOT NULL CHECK (
                                 monitor_window_seconds > 0 AND
                                 monitor_window_seconds <= 31536000),
      task_queue               TEXT NOT NULL CHECK (
                                 length(trim(task_queue)) BETWEEN 1 AND 256),
      client_contract_version  INTEGER NOT NULL CHECK (
                                 client_contract_version > 0),
      client_argv_json         TEXT NOT NULL CHECK (
                                 json_valid(client_argv_json) AND
                                 json_type(client_argv_json)='array' AND
                                 length(client_argv_json) BETWEEN 3 AND 8192),
      client_artifact_digest   TEXT NOT NULL CHECK (
                                 length(client_artifact_digest)=64 AND
                                 client_artifact_digest=lower(
                                   client_artifact_digest) AND
                                 client_artifact_digest NOT GLOB
                                   '*[^0-9a-f]*'),
      created_at               TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_request_matches_ship
      BEFORE INSERT ON fix_branch_ship_request
      WHEN NOT EXISTS (
        SELECT 1 FROM fix_branch_ship ship
        WHERE ship.id=NEW.ship_id
          AND ship.requested_by=NEW.requested_by
          AND ship.workflow_id=(
            'release:' || NEW.repo || ':' || ship.tested_sha ||
            ':ship:' || NEW.launch_generation
          )
      )
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship request does not match its ship claim'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_request_bounded
      BEFORE INSERT ON fix_branch_ship_request
      WHEN length(NEW.repo)>512 OR length(NEW.project)>256
        OR length(NEW.domain)>256 OR length(NEW.requested_by)>256
        OR length(NEW.task_queue)>256
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship request exceeds its bounds'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_request_exact_client
      BEFORE INSERT ON fix_branch_ship_request
      WHEN NEW.client_argv_json IS NULL
        OR NOT json_valid(NEW.client_argv_json)
        OR json_type(NEW.client_argv_json)<>'array'
        OR length(NEW.client_argv_json) NOT BETWEEN 3 AND 8192
        OR json_array_length(NEW.client_argv_json) NOT BETWEEN 1 AND 32
        OR EXISTS (
          SELECT 1 FROM json_each(NEW.client_argv_json)
          WHERE type<>'text' OR length(value) NOT BETWEEN 1 AND 1024
            OR instr(value,char(0))
        )
        OR NEW.client_artifact_digest IS NULL
        OR length(NEW.client_artifact_digest)<>64
        OR NEW.client_artifact_digest<>lower(NEW.client_artifact_digest)
        OR NEW.client_artifact_digest GLOB '*[^0-9a-f]*'
        OR instr(NEW.repo,char(0)) OR instr(NEW.project,char(0))
        OR instr(NEW.domain,char(0)) OR instr(NEW.requested_by,char(0))
        OR instr(NEW.task_queue,char(0)) OR instr(NEW.client_argv_json,char(0))
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship request has an invalid exact client contract'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_request_immutable
      BEFORE UPDATE ON fix_branch_ship_request
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship requests are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_request_no_delete
      BEFORE DELETE ON fix_branch_ship_request
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship requests are append-only'); END
    """,
    """
    CREATE TABLE IF NOT EXISTS fix_branch_ship_launch_event (
      id            INTEGER PRIMARY KEY AUTOINCREMENT,
      ship_id       INTEGER NOT NULL REFERENCES fix_branch_ship(id),
      attempt_no    INTEGER NOT NULL CHECK (attempt_no > 0),
      state         TEXT NOT NULL CHECK (
                      state IN ('launching','launched','failed')),
      attempt_token TEXT NOT NULL CHECK (
                      length(attempt_token)=32 AND
                      attempt_token=lower(attempt_token) AND
                      attempt_token NOT GLOB '*[^0-9a-f]*'),
      workflow_id   TEXT CHECK (
                      workflow_id IS NULL OR (
                        length(trim(workflow_id)) BETWEEN 1 AND 1024 AND
                        instr(workflow_id,char(0))=0)),
      temporal_run_id TEXT CHECK (
                      temporal_run_id IS NULL OR (
                        length(trim(temporal_run_id)) BETWEEN 1 AND 1024 AND
                        instr(temporal_run_id,char(0))=0)),
      detail        TEXT NOT NULL DEFAULT '' CHECK (length(detail) <= 16384),
      created_at    TEXT NOT NULL DEFAULT (datetime('now')),
      UNIQUE (ship_id, attempt_no, state),
      CHECK (
        (state='launched' AND workflow_id IS NOT NULL
          AND temporal_run_id IS NOT NULL)
        OR
        (state IN ('launching','failed') AND workflow_id IS NULL
          AND temporal_run_id IS NULL)
      )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fix_branch_ship_launch_event
      ON fix_branch_ship_launch_event(ship_id,id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_sequence
      BEFORE INSERT ON fix_branch_ship_launch_event
      WHEN NEW.state='launching' AND NEW.attempt_no <> COALESCE((
        SELECT MAX(attempt_no)+1 FROM fix_branch_ship_launch_event
        WHERE ship_id=NEW.ship_id AND state='launching'
      ), 1)
      BEGIN SELECT RAISE(ABORT,
        'ship launch attempts must be contiguous'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_after_success
      BEFORE INSERT ON fix_branch_ship_launch_event
      WHEN NEW.state='launching' AND EXISTS (
        SELECT 1 FROM fix_branch_ship_launch_event latest
        WHERE latest.id=(
          SELECT MAX(id) FROM fix_branch_ship_launch_event
          WHERE ship_id=NEW.ship_id
        ) AND latest.state='launched'
      )
      BEGIN SELECT RAISE(ABORT,
        'a launched ship cannot start again'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_terminal_lineage
      BEFORE INSERT ON fix_branch_ship_launch_event
      WHEN NEW.state IN ('launched','failed') AND NOT EXISTS (
        SELECT 1 FROM fix_branch_ship_launch_event start
        WHERE start.id=(
          SELECT MAX(id) FROM fix_branch_ship_launch_event
          WHERE ship_id=NEW.ship_id
        )
          AND start.ship_id=NEW.ship_id
          AND start.attempt_no=NEW.attempt_no
          AND start.state='launching'
          AND start.attempt_token=NEW.attempt_token
      )
      BEGIN SELECT RAISE(ABORT,
        'ship launch result lacks its current exact claim'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_execution_exact
      BEFORE INSERT ON fix_branch_ship_launch_event
      WHEN (
        NEW.state='launched' AND (
          NEW.workflow_id IS NULL OR NEW.temporal_run_id IS NULL
          OR length(trim(NEW.workflow_id)) NOT BETWEEN 1 AND 1024
          OR length(trim(NEW.temporal_run_id)) NOT BETWEEN 1 AND 1024
          OR instr(NEW.workflow_id,char(0))
          OR instr(NEW.temporal_run_id,char(0))
          OR NOT EXISTS (
            SELECT 1 FROM fix_branch_ship ship
            WHERE ship.id=NEW.ship_id
              AND ship.workflow_id=NEW.workflow_id
          )
        )
      ) OR (
        NEW.state IN ('launching','failed') AND
        (NEW.workflow_id IS NOT NULL OR NEW.temporal_run_id IS NOT NULL)
      )
      BEGIN SELECT RAISE(ABORT,
        'ship launch event lacks its exact Temporal execution binding'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_one_terminal
      BEFORE INSERT ON fix_branch_ship_launch_event
      WHEN NEW.state IN ('launched','failed') AND EXISTS (
        SELECT 1 FROM fix_branch_ship_launch_event terminal
        WHERE terminal.ship_id=NEW.ship_id
          AND terminal.attempt_no=NEW.attempt_no
          AND terminal.state IN ('launched','failed')
      )
      BEGIN SELECT RAISE(ABORT,
        'ship launch attempt already has a result'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_event_immutable
      BEFORE UPDATE ON fix_branch_ship_launch_event
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship launch events are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_ship_launch_event_no_delete
      BEFORE DELETE ON fix_branch_ship_launch_event
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship launch events are append-only'); END
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_fix_branch_ship_launch_execution
      ON fix_branch_ship_launch_event(workflow_id,temporal_run_id)
      WHERE state='launched'
    """,
)

_MIGRATION_1_TO_2 = (
    """
    ALTER TABLE fix_branch_ship_request ADD COLUMN client_argv_json TEXT CHECK (
      client_argv_json IS NULL OR (
        json_valid(client_argv_json) AND
        json_type(client_argv_json)='array' AND
        length(client_argv_json) BETWEEN 3 AND 8192))
    """,
    """
    ALTER TABLE fix_branch_ship_request ADD COLUMN client_artifact_digest TEXT CHECK (
      client_artifact_digest IS NULL OR (
        length(client_artifact_digest)=64 AND
        client_artifact_digest=lower(client_artifact_digest) AND
        client_artifact_digest NOT GLOB '*[^0-9a-f]*'))
    """,
    _SCHEMA_STATEMENTS[3],
)

_MIGRATION_2_TO_3 = (
    """
    ALTER TABLE fix_branch_ship_request ADD COLUMN identity_source TEXT CHECK (
      identity_source IS NULL OR (
        length(trim(identity_source)) BETWEEN 1 AND 256 AND
        instr(identity_source,char(0))=0))
    """,
    """
    CREATE TRIGGER fix_branch_ship_request_identity_source
      BEFORE INSERT ON fix_branch_ship_request
      WHEN NEW.identity_source IS NULL
        OR length(trim(NEW.identity_source)) NOT BETWEEN 1 AND 256
        OR instr(NEW.identity_source,char(0))
      BEGIN SELECT RAISE(ABORT,
        'fix branch ship request requires bounded identity provenance'); END
    """,
)

_MIGRATION_3_TO_4 = (
    """
    ALTER TABLE fix_branch_ship_launch_event ADD COLUMN workflow_id TEXT CHECK (
      workflow_id IS NULL OR (
        length(trim(workflow_id)) BETWEEN 1 AND 1024 AND
        instr(workflow_id,char(0))=0))
    """,
    """
    ALTER TABLE fix_branch_ship_launch_event ADD COLUMN temporal_run_id TEXT CHECK (
      temporal_run_id IS NULL OR (
        length(trim(temporal_run_id)) BETWEEN 1 AND 1024 AND
        instr(temporal_run_id,char(0))=0))
    """,
    _SCHEMA_STATEMENTS[11],
    _SCHEMA_STATEMENTS[-1],
)


def _migration_statements(current: int) -> tuple[str, ...]:
    if current == 0:
        return _SCHEMA_STATEMENTS + _MIGRATION_2_TO_3
    if current == 1:
        return _MIGRATION_1_TO_2 + _MIGRATION_2_TO_3 + _MIGRATION_3_TO_4
    if current == 2:
        return _MIGRATION_2_TO_3 + _MIGRATION_3_TO_4
    if current == 3:
        return _MIGRATION_3_TO_4
    raise RuntimeError(f"unsupported ship-launch schema version {current}")


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM fix_branch_ship_schema_version WHERE component=?",
            (_SCHEMA_COMPONENT,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row["version"]) if row is not None else 0


def _ensure_schema(conn: sqlite3.Connection, *, before_version_write=None) -> None:
    """Install the whole ledger atomically once; never drop live triggers."""
    current = _schema_version(conn)
    if current == _SCHEMA_VERSION:
        return
    if current > _SCHEMA_VERSION:
        raise RuntimeError("ship-launch schema is newer than this program")
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        current = _schema_version(conn)
        if current == _SCHEMA_VERSION:
            if owns_transaction:
                conn.commit()
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fix_branch_ship_schema_version ("
            "component TEXT PRIMARY KEY, version INTEGER NOT NULL CHECK(version > 0),"
            "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        statements = _migration_statements(current)
        for statement in statements:
            conn.execute(statement)
        if before_version_write is not None:
            before_version_write(conn)
        if current == 0:
            conn.execute(
                "INSERT INTO fix_branch_ship_schema_version(component,version) "
                "VALUES (?,?)", (_SCHEMA_COMPONENT, _SCHEMA_VERSION)
            )
        else:
            conn.execute(
                "UPDATE fix_branch_ship_schema_version SET version=?,"
                "applied_at=datetime('now') WHERE component=? AND version=?",
                (_SCHEMA_VERSION, _SCHEMA_COMPONENT, current),
            )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()



class ShipStateRefused(Exception):
    def __init__(self, reason: str, detail: str):
        self.reason = reason
        self.detail = detail
        super().__init__(f"[{reason}] {detail}")


def init() -> None:
    from bin import fix_branches

    fix_branches.init()
    with dbutil.connect() as conn:
        _ensure_schema(conn)


@contextmanager
def launch_lock(fix_branch_id: int):
    """Exclusive process-crash-safe lock for one branch's external launch."""
    lock_dir = dbutil.data_home() / "ship-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / f"branch-{fix_branch_id}.lock").open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _latest(conn: sqlite3.Connection, table: str, where: str, value: int):
    return conn.execute(
        f"SELECT * FROM {table} WHERE {where}=? ORDER BY id DESC LIMIT 1",
        (value,),
    ).fetchone()


def _refuse(branch: sqlite3.Row, reason: str, detail: str = "") -> None:
    suffix = f": {detail}" if detail else ""
    raise ShipStateRefused(
        reason,
        f"fix_branch {branch['id']} ({branch['branch_name']}) status="
        f"{branch['status']} head={branch['head_sha'][:12]}{suffix}",
    )


def _approval_and_validation(
    conn: sqlite3.Connection, branch: sqlite3.Row
) -> tuple[sqlite3.Row, sqlite3.Row]:
    approval = conn.execute(
        "SELECT review.* FROM fix_branch_review review "
        "JOIN approval_event event ON event.id=review.approval_event_id "
        "WHERE review.fix_branch_id=? AND review.decision='approve' "
        "AND review.tested_sha=? AND event.decision='approved' "
        "AND event.approver=review.reviewer ORDER BY review.id DESC LIMIT 1",
        (branch["id"], branch["head_sha"]),
    ).fetchone()
    if approval is None:
        _refuse(branch, "approval-not-current")
    validation = conn.execute(
        "SELECT * FROM fix_branch_validation WHERE fix_branch_id=? "
        "AND tested_sha=? ORDER BY id DESC LIMIT 1",
        (branch["id"], branch["head_sha"]),
    ).fetchone()
    if validation is None or validation["passed"] != 1:
        _refuse(branch, "no-passing-validation")
    return approval, validation


def _request_dict(row: sqlite3.Row) -> dict:
    client_json = row["client_argv_json"]
    digest = row["client_artifact_digest"]
    if client_json is None or digest is None or row["identity_source"] is None:
        raise ShipStateRefused(
            "recovery-unavailable",
            "legacy in-flight ship has no exact client and identity contract",
        )
    return {
        "repo": row["repo"],
        "project": row["project"],
        "domain": row["domain"],
        "requested_by": row["requested_by"],
        "identity_source": row["identity_source"],
        "launch_generation": row["launch_generation"],
        "approval_timeout_seconds": row["approval_timeout_seconds"],
        "monitor_window_seconds": row["monitor_window_seconds"],
        "task_queue": row["task_queue"],
        "client_contract_version": row["client_contract_version"],
        "client_argv": json.loads(client_json),
        "client_artifact_digest": digest,
    }


def _validate_request(
    *,
    requested_by: str,
    repo: str,
    identity_source: str,
    project: str,
    domain: str,
    approval_timeout_seconds: float,
    monitor_window_seconds: float,
    task_queue: str,
    client_contract_version: int,
    client_argv: list[str],
    client_artifact_digest: str,
) -> tuple[str, str, str]:
    requested_by = (requested_by or "").strip()
    identity_source = (identity_source or "").strip()
    if not requested_by:
        raise ShipStateRefused("no-identity", "requested_by must be non-empty")
    if not identity_source:
        raise ShipStateRefused("no-identity", "identity_source must be non-empty")
    request_fields = (repo, project, domain, requested_by, identity_source, task_queue)
    if any(not isinstance(value, str) for value in request_fields):
        raise ValueError("ship request fields must be strings")
    if not repo.strip() or not task_queue.strip():
        raise ValueError("repo and task_queue must be non-empty")
    bounds = (
        (repo, 512),
        (project, 256),
        (domain, 256),
        (requested_by, 256),
        (identity_source, 256),
        (task_queue, 256),
    )
    if any("\x00" in value or len(value) > limit for value, limit in bounds):
        raise ValueError("ship request fields must be bounded strings without NUL")
    timeouts = (approval_timeout_seconds, monitor_window_seconds)
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0 < float(value) <= 31_536_000
        for value in timeouts
    ):
        raise ValueError(
            "release timeouts must be finite and between 0 and 31536000"
        )
    if (
        isinstance(client_contract_version, bool)
        or not isinstance(client_contract_version, int)
        or client_contract_version <= 0
    ):
        raise ValueError("client_contract_version must be a positive integer")
    if (
        not isinstance(client_argv, list)
        or not 1 <= len(client_argv) <= 32
        or any(
            not isinstance(value, str)
            or not value
            or len(value) > 1024
            or "\x00" in value
            for value in client_argv
        )
    ):
        raise ValueError("client_argv must contain 1..32 bounded strings")
    client_argv_json = json.dumps(client_argv, separators=(",", ":"))
    if len(client_argv_json) > 8192:
        raise ValueError("client_argv serialized form exceeds 8192 bytes")
    if not re.fullmatch(r"[0-9a-f]{64}", client_artifact_digest or ""):
        raise ValueError("client_artifact_digest must be 64 lowercase hex characters")
    return requested_by, identity_source, client_argv_json


def claim_launch(
    fix_branch_id: int,
    *,
    requested_by: str,
    identity_source: str,
    repo: str,
    project: str,
    domain: str,
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    monitor_window_seconds: float = DEFAULT_MONITOR_WINDOW_SECONDS,
    task_queue: str = DEFAULT_RELEASE_TASK_QUEUE,
    client_contract_version: int = RELEASE_LAUNCH_CONTRACT_VERSION,
    client_argv: list[str] | None = None,
    client_artifact_digest: str | None = None,
) -> dict:
    """Atomically claim a new launch or recover its complete exact request."""
    init()
    with dbutil.connect(immediate=True) as conn:
        branch = conn.execute(
            "SELECT * FROM fix_branch WHERE id=?", (fix_branch_id,)
        ).fetchone()
        if branch is None:
            raise LookupError(f"no fix_branch with id {fix_branch_id}")

        if branch["status"] == "approved":
            requested_by, identity_source, client_argv_json = _validate_request(
                requested_by=requested_by,
                repo=repo,
                identity_source=identity_source,
                project=project,
                domain=domain,
                approval_timeout_seconds=approval_timeout_seconds,
                monitor_window_seconds=monitor_window_seconds,
                task_queue=task_queue,
                client_contract_version=client_contract_version,
                client_argv=client_argv,
                client_artifact_digest=client_artifact_digest,
            )
            assert client_argv is not None
            assert client_artifact_digest is not None
            if not _SHA_RE.fullmatch(branch["head_sha"]):
                _refuse(branch, "stale", "registered head is not a commit SHA")
            approval, validation = _approval_and_validation(conn, branch)
            prior = _latest(conn, "fix_branch_ship", "fix_branch_id", fix_branch_id)
            if prior is not None and (
                prior["approval_review_id"] is None
                or prior["validation_id"] is None
                or approval["id"] <= prior["approval_review_id"]
                or validation["id"] <= prior["validation_id"]
            ):
                _refuse(
                    branch,
                    "rolled-back",
                    "shipping again requires newer validation and approval",
                )
            launch_generation = uuid.uuid4().hex
            workflow_id = workflow_id_for(
                repo, branch["head_sha"], launch_generation
            )
            cur = conn.execute(
                "INSERT INTO fix_branch_ship(fix_branch_id,workflow_id,tested_sha,"
                "requested_by,approval_review_id,validation_id) VALUES (?,?,?,?,?,?)",
                (
                    fix_branch_id,
                    workflow_id,
                    branch["head_sha"],
                    requested_by,
                    approval["id"],
                    validation["id"],
                ),
            )
            ship_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO fix_branch_ship_request("
                "ship_id,repo,project,domain,requested_by,identity_source,launch_generation,"
                "approval_timeout_seconds,monitor_window_seconds,task_queue,"
                "client_contract_version,client_argv_json,client_artifact_digest) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ship_id,
                    repo,
                    project,
                    domain,
                    requested_by,
                    identity_source,
                    launch_generation,
                    float(approval_timeout_seconds),
                    float(monitor_window_seconds),
                    task_queue,
                    client_contract_version,
                    client_argv_json,
                    client_artifact_digest,
                ),
            )
            changed = conn.execute(
                "UPDATE fix_branch SET status='shipping',updated_at=datetime('now') "
                "WHERE id=? AND status='approved' AND head_sha=?",
                (fix_branch_id, branch["head_sha"]),
            )
            if changed.rowcount != 1:
                raise RuntimeError("branch changed while its ship claim was recorded")
            attempt_no = 1
            recovered = False
            request = {
                "repo": repo,
                "project": project,
                "domain": domain,
                "requested_by": requested_by,
                "launch_generation": launch_generation,
                "approval_timeout_seconds": float(approval_timeout_seconds),
                "identity_source": identity_source,
                "monitor_window_seconds": float(monitor_window_seconds),
                "task_queue": task_queue,
                "client_contract_version": client_contract_version,
                "client_argv": list(client_argv),
                "client_artifact_digest": client_artifact_digest,
            }
        elif branch["status"] == "shipping":
            ship = _latest(conn, "fix_branch_ship", "fix_branch_id", fix_branch_id)
            if ship is None or ship["tested_sha"] != branch["head_sha"]:
                _refuse(
                    branch, "recovery-unavailable", "ship claim is missing or stale"
                )
            request_row = conn.execute(
                "SELECT * FROM fix_branch_ship_request WHERE ship_id=?",
                (ship["id"],),
            ).fetchone()
            if request_row is None:
                _refuse(
                    branch,
                    "recovery-unavailable",
                    "legacy in-flight ship has no immutable request contract",
                )
            request = _request_dict(request_row)
            if request["client_contract_version"] != client_contract_version:
                _refuse(
                    branch,
                    "recovery-contract-version",
                    "persisted release client contract version is unsupported",
                )
            expected_workflow_id = workflow_id_for(
                request["repo"], ship["tested_sha"], request["launch_generation"]
            )
            if ship["workflow_id"] != expected_workflow_id:
                _refuse(
                    branch,
                    "recovery-unavailable",
                    "workflow id does not match the immutable request contract",
                )
            last_event = _latest(
                conn, "fix_branch_ship_launch_event", "ship_id", int(ship["id"])
            )
            if last_event is not None and last_event["state"] == "launched":
                temporal_run_id = last_event["temporal_run_id"]
                if (
                    last_event["workflow_id"] != ship["workflow_id"]
                    or not temporal_run_id
                ):
                    _refuse(
                        branch,
                        "recovery-unavailable",
                        "successful launch has no exact Temporal execution binding",
                    )
                conn.commit()
                return {
                    "ship_id": int(ship["id"]),
                    "workflow_id": ship["workflow_id"],
                    "head_sha": ship["tested_sha"],
                    "request": request,
                    "should_launch": False,
                    "recovered": True,
                    "attempt_no": int(last_event["attempt_no"]),
                    "attempt_token": last_event["attempt_token"],
                    "temporal_run_id": temporal_run_id,
                }
            ship_id = int(ship["id"])
            attempt_no = int(
                conn.execute(
                    "SELECT COALESCE(MAX(attempt_no),0)+1 AS n "
                    "FROM fix_branch_ship_launch_event "
                    "WHERE ship_id=? AND state='launching'",
                    (ship_id,),
                ).fetchone()["n"]
            )
            recovered = True
            workflow_id = ship["workflow_id"]
        else:
            reason = {
                "stale": "stale",
                "failed": "failed",
                "rejected": "rejected",
                "shipped": "already-shipped",
                "rolled-back": "rolled-back",
            }.get(branch["status"], "not-approved")
            _refuse(branch, reason)

        attempt_token = uuid.uuid4().hex
        assert _TOKEN_RE.fullmatch(attempt_token)
        conn.execute(
            "INSERT INTO fix_branch_ship_launch_event(ship_id,attempt_no,state,"
            "attempt_token,detail) VALUES (?,?,'launching',?,?)",
            (
                ship_id,
                attempt_no,
                attempt_token,
                "recovered durable claim" if recovered else "initial durable claim",
            ),
        )
        conn.commit()
        return {
            "ship_id": ship_id,
            "workflow_id": workflow_id,
            "head_sha": branch["head_sha"],
            "request": request,
            "should_launch": True,
            "recovered": recovered,
            "attempt_no": attempt_no,
            "attempt_token": attempt_token,
        }




def finish_launch(
    claim: dict,
    *,
    state: str,
    detail: str = "",
    workflow_id: str | None = None,
    temporal_run_id: str | None = None,
) -> int:
    """Append the terminal result and, on success, its exact execution."""
    if state not in ("launched", "failed"):
        raise ValueError("ship launch result must be launched or failed")
    if state == "launched":
        if workflow_id != claim["workflow_id"]:
            raise ValueError("launched workflow_id must match the durable claim")
        if (
            not isinstance(temporal_run_id, str)
            or temporal_run_id != temporal_run_id.strip()
            or not temporal_run_id
            or len(temporal_run_id) > 1024
            or "\x00" in temporal_run_id
        ):
            raise ValueError("temporal_run_id must be a non-empty bounded string")
    elif workflow_id is not None or temporal_run_id is not None:
        raise ValueError("a failed launch cannot carry an execution binding")
    bounded = detail
    if len(bounded) > MAX_EVENT_DETAIL:
        bounded = bounded[: MAX_EVENT_DETAIL - 32] + "\n...[detail truncated]"
    init()
    with dbutil.connect(immediate=True) as conn:
        latest = _latest(
            conn, "fix_branch_ship_launch_event", "ship_id", claim["ship_id"]
        )
        if (
            latest is None
            or latest["state"] != "launching"
            or latest["attempt_no"] != claim["attempt_no"]
            or latest["attempt_token"] != claim["attempt_token"]
        ):
            raise RuntimeError("ship launch claim is no longer current")
        cur = conn.execute(
            "INSERT INTO fix_branch_ship_launch_event(ship_id,attempt_no,state,"
            "attempt_token,workflow_id,temporal_run_id,detail) VALUES (?,?,?,?,?,?,?)",
            (
                claim["ship_id"],
                claim["attempt_no"],
                state,
                claim["attempt_token"],
                workflow_id,
                temporal_run_id,
                bounded,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def launch_history(ship_id: int) -> list[dict]:
    init()
    with dbutil.connect(readonly=True) as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM fix_branch_ship_launch_event "
                "WHERE ship_id=? ORDER BY id",
                (ship_id,),
            ).fetchall()
        ]
