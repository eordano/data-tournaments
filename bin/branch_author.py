#!/usr/bin/env python3
"""WorkOrder -> fix-branch authoring bridge.

Backends: FixtureBackend (backend_config ``{'files': {relpath: content}, 'label': str}``)
and CommandBackend (``{'argv': [...], 'timeout_s': int}``; runs in the worktree with
WORKORDER_REF / BASE_SHA / BRANCH_NAME plus validated ``author_context`` in env;
nonzero exit, an EMPTY diff, or a staged path outside canonical
``WorkOrder.files`` raises AuthoringError).

Invariants: the full authoring contract is durable before a backend runs; every
candidate starts from ONE pinned base SHA in a detached throwaway worktree, is
verified and hidden-ref anchored before publication, and is then published,
registered, and attributed by one DB -> Git locked transition. Recovery adopts that
exact candidate across every crash window; it never silently advances to a new base
or consumes a second work order. Candidates are never merged. Routing
(docs/design/priority-tournament.md, "The handoff"): only AUTHORABLE_WORK_TYPES
reach a backend; ``investigation`` or an unknown type raises NotAuthorable before
authoring and is recorded in work_type_refusal. Provenance stores the backend kind
and a safe config summary, never secrets, plus exact SHAs and patch digest.

CLI (debug aid): ``author`` / ``author-candidates`` ``--repo R --config CONFIG.json``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, fix_branches, gitutil
from bin.campaign_result import (
    normalise_reason as normalise_work_order_refusal_reason,
)
from bin.cliutil import subcommands
from bin.fix_branches import ALLOW_UNRESOLVED_HELP
from bin.process_stream import run_with_live_output, MAX_AGENT_LIVE_BYTES
from bin.workorder import (
    WORK_TYPES,
    canonical_workorder_files,
    workorder_scope_violations,
)

BACKENDS = ("fixture", "command")

AUTHORABLE_WORK_TYPES = ("bug-fix", "feature", "change-request", "refactor")
HUMAN_WORK_TYPES = ("investigation",)

# A command backend may opt into this small protocol. It lets an isolated
# coding agent distinguish "the ranked contract is false in this checkout"
# from an infrastructure or authoring failure without writing a sentinel into
# the source tree. The public marker is diagnostic-only; authority is the
# private nonce-bound host control record.
COMMAND_REFUSAL_EXIT_CODE = 78
HOST_REFUSAL_CONTROL_ENV = "CAMPAIGN_HOST_REFUSAL_CONTROL"
HOST_REFUSAL_NONCE_ENV = "CAMPAIGN_HOST_REFUSAL_NONCE"
MAX_HOST_REFUSAL_BYTES = 2048
_HOST_REFUSAL_NONCE_RE = re.compile(r"[0-9a-f]{64}")


def _take_host_refusal(path: Path, expected_nonce: str) -> str:
    """Consume one private host-side refusal record without following special files."""
    if not _HOST_REFUSAL_NONCE_RE.fullmatch(expected_nonce):
        raise ValueError("host refusal nonce is malformed")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = None
    try:
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise ValueError("host refusal control record is absent or unsafe") from exc
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("host refusal control record must be a regular file")
        if not 1 <= metadata.st_size <= MAX_HOST_REFUSAL_BYTES:
            raise ValueError(
                f"host refusal control record must be 1..{MAX_HOST_REFUSAL_BYTES} bytes"
            )
        raw = os.read(descriptor, MAX_HOST_REFUSAL_BYTES + 1)
        if len(raw) != metadata.st_size or os.read(descriptor, 1):
            raise ValueError("host refusal control record changed while it was read")
        final_metadata = os.fstat(descriptor)
        if (
            final_metadata.st_dev,
            final_metadata.st_ino,
            final_metadata.st_mode,
            final_metadata.st_size,
            final_metadata.st_mtime_ns,
        ) != (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_size,
            metadata.st_mtime_ns,
        ):
            raise ValueError("host refusal control record changed while it was read")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("host refusal control record is not UTF-8 JSON") from exc
        if not isinstance(result, dict) or set(result) != {
            "nonce",
            "reason",
            "status",
        }:
            raise ValueError(
                "host refusal control record must contain exactly nonce, reason and status"
            )
        if result["status"] != "refuted":
            raise ValueError("host refusal control status must be 'refuted'")
        if not isinstance(result["nonce"], str) or not secrets.compare_digest(
            result["nonce"], expected_nonce
        ):
            raise ValueError("host refusal control nonce does not match")
        return normalise_work_order_refusal_reason(result["reason"])
    finally:
        if descriptor is not None:
            os.close(descriptor)
        with suppress(OSError):
            path.unlink()


class AuthoringError(RuntimeError):
    """Backend produced no usable patch (nonzero exit, empty diff, bad config). Nothing registered, nothing written."""


class CommandExecutionError(AuthoringError):
    """The backend started but exited unsuccessfully; distinct from launch failure."""


class WorkOrderRefused(RuntimeError):
    """Backend proved the work-order false; dispatch routes it to a person."""

    def __init__(self, detail: str, refusal_id: int | None = None):
        self.refusal_id = refusal_id
        super().__init__(detail)


class NotAuthorable(RuntimeError):
    """work_type is not mechanically authorable; no backend was asked. Not an AuthoringError. ``work_type`` / ``workorder_ref`` attributes allow routing without parsing the message."""

    def __init__(self, work_type: str, workorder_ref: str = "", refusal_id=None):
        self.work_type = work_type
        self.workorder_ref = workorder_ref
        self.refusal_id = refusal_id
        detail = (
            f"work_type {work_type!r} is a human task"
            if work_type in WORK_TYPES
            else f"work_type {work_type!r} is not one of {WORK_TYPES}"
        )
        super().__init__(
            f"refusing to author {workorder_ref or '(no workorder)'}: {detail}; "
            f"authorable types are {AUTHORABLE_WORK_TYPES}. Route it to a "
            "person — this is not an authoring failure."
        )


def is_authorable(work_type: str | None) -> bool:
    """``None`` = caller carries no work type; routing not enforced."""
    return work_type is None or work_type in AUTHORABLE_WORK_TYPES


_WORK_TYPE_REFUSAL_DDL = """
CREATE TABLE IF NOT EXISTS work_type_refusal (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  workorder_ref TEXT,
  work_type     TEXT NOT NULL,
  repo_path     TEXT NOT NULL DEFAULT '',
  branch_name   TEXT NOT NULL DEFAULT '',
  disposition   TEXT NOT NULL DEFAULT 'route-to-human'
                CHECK (disposition IN ('route-to-human')),
  detail        TEXT NOT NULL DEFAULT '',
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_work_type_refusal_ref
  ON work_type_refusal(workorder_ref);
CREATE TRIGGER IF NOT EXISTS work_type_refusal_immutable
  BEFORE UPDATE ON work_type_refusal
  BEGIN SELECT RAISE(ABORT, 'work_type_refusal rows are immutable'); END;
CREATE TRIGGER IF NOT EXISTS work_type_refusal_no_delete
  BEFORE DELETE ON work_type_refusal
  BEGIN SELECT RAISE(ABORT, 'work_type_refusal rows are append-only'); END;
"""


_AUTHOR_TRANSITION_SCHEMA_COMPONENT = "branch-author-transition"
_AUTHOR_TRANSITION_SCHEMA_VERSION = 2
_AUTHOR_TRANSITION_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS branch_author_transition (
      id                     INTEGER PRIMARY KEY AUTOINCREMENT,
      repo_path              TEXT NOT NULL,
      branch_name            TEXT NOT NULL,
      base_ref               TEXT NOT NULL,
      base_sha               TEXT NOT NULL CHECK (
                               length(base_sha)=40 AND base_sha=lower(base_sha) AND
                               base_sha NOT GLOB '*[^0123456789abcdef]*'),
      backend                TEXT NOT NULL CHECK (backend IN ('fixture','command')),
      requested_workorder_ref TEXT,
      stored_workorder_ref   TEXT,
      finding_id             INTEGER REFERENCES finding(id),
      allow_unresolved       INTEGER NOT NULL CHECK (allow_unresolved IN (0,1)),
      work_type              TEXT NOT NULL,
      workorder_files        TEXT NOT NULL CHECK (json_valid(workorder_files)),
      provenance             TEXT NOT NULL CHECK (json_valid(provenance)),
      author_context_digest  TEXT NOT NULL CHECK (
                               length(author_context_digest)=64 AND
                               author_context_digest=lower(author_context_digest) AND
                               author_context_digest NOT GLOB '*[^0123456789abcdef]*'),
      contract_digest        TEXT NOT NULL UNIQUE CHECK (
                               length(contract_digest)=64 AND
                               contract_digest=lower(contract_digest) AND
                               contract_digest NOT GLOB '*[^0123456789abcdef]*'),
      created_at             TEXT NOT NULL DEFAULT (datetime('now')),
      UNIQUE(repo_path, branch_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS branch_author_transition_candidate (
      id             INTEGER PRIMARY KEY AUTOINCREMENT,
      transition_id  INTEGER NOT NULL UNIQUE REFERENCES branch_author_transition(id),
      head_sha       TEXT NOT NULL CHECK (
                       length(head_sha)=40 AND head_sha=lower(head_sha) AND
                       head_sha NOT GLOB '*[^0123456789abcdef]*'),
      patch_digest   TEXT NOT NULL CHECK (
                       length(patch_digest)=64 AND patch_digest=lower(patch_digest) AND
                       patch_digest NOT GLOB '*[^0123456789abcdef]*'),
      created_at     TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS branch_author_transition_event (
      id             INTEGER PRIMARY KEY AUTOINCREMENT,
      transition_id  INTEGER NOT NULL UNIQUE REFERENCES branch_author_transition(id),
      kind           TEXT NOT NULL CHECK (kind IN ('finalized','refused')),
      fix_branch_id  INTEGER UNIQUE REFERENCES fix_branch(id),
      authoring_id   INTEGER UNIQUE REFERENCES branch_authoring(id),
      refusal_id     INTEGER UNIQUE REFERENCES work_type_refusal(id),
      detail         TEXT NOT NULL DEFAULT '' CHECK (length(detail) <= 480),
      created_at     TEXT NOT NULL DEFAULT (datetime('now')),
      CHECK (
        (kind='finalized' AND fix_branch_id IS NOT NULL AND
         authoring_id IS NOT NULL AND refusal_id IS NULL AND detail='') OR
        (kind='refused' AND fix_branch_id IS NULL AND authoring_id IS NULL AND
         refusal_id IS NOT NULL AND length(detail) BETWEEN 1 AND 480)
      )
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_immutable
      BEFORE UPDATE ON branch_author_transition
      BEGIN SELECT RAISE(ABORT, 'branch_author_transition rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_no_delete
      BEFORE DELETE ON branch_author_transition
      BEGIN SELECT RAISE(ABORT, 'branch_author_transition rows are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_candidate_immutable
      BEFORE UPDATE ON branch_author_transition_candidate
      BEGIN SELECT RAISE(ABORT,
        'branch_author_transition_candidate rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_candidate_no_delete
      BEFORE DELETE ON branch_author_transition_candidate
      BEGIN SELECT RAISE(ABORT,
        'branch_author_transition_candidate rows are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_event_immutable
      BEFORE UPDATE ON branch_author_transition_event
      BEGIN SELECT RAISE(ABORT,
        'branch_author_transition_event rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_event_no_delete
      BEFORE DELETE ON branch_author_transition_event
      BEGIN SELECT RAISE(ABORT,
        'branch_author_transition_event rows are append-only'); END
    """,
)


def _author_transition_schema_version(conn) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM fix_branch_schema_version WHERE component=?",
            (_AUTHOR_TRANSITION_SCHEMA_COMPONENT,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row["version"]) if row is not None else 0


def _migrate_author_transition_v1_to_v2(conn) -> None:
    """Add attempt identity and conservatively label any v1 provenance."""
    conn.execute("DROP TRIGGER IF EXISTS branch_author_transition_candidate_immutable")
    conn.execute("DROP TRIGGER IF EXISTS branch_authoring_immutable")
    transition_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(branch_author_transition)")
    }
    if "contract_version" not in transition_columns:
        conn.execute(
            "ALTER TABLE branch_author_transition ADD COLUMN contract_version "
            "INTEGER NOT NULL DEFAULT 1"
        )
    candidate_columns = {
        row[1]
        for row in conn.execute("PRAGMA table_info(branch_author_transition_candidate)")
    }
    if "attempt_id" not in candidate_columns:
        conn.execute(
            "ALTER TABLE branch_author_transition_candidate ADD COLUMN "
            "attempt_id INTEGER REFERENCES branch_author_attempt(id)"
        )
    authoring_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(branch_authoring)")
    }
    if "author_attempt_id" not in authoring_columns:
        conn.execute(
            "ALTER TABLE branch_authoring ADD COLUMN author_attempt_id INTEGER"
        )
    for statement in _AUTHOR_ATTEMPT_SCHEMA[:2]:
        conn.execute(statement)

    legacy = conn.execute(
        "SELECT t.*,c.id AS candidate_id,c.patch_digest AS candidate_patch_digest,"
        "e.kind AS terminal_kind,e.authoring_id,e.refusal_id,"
        "e.detail AS terminal_detail FROM branch_author_transition t "
        "LEFT JOIN branch_author_transition_candidate c ON c.transition_id=t.id "
        "LEFT JOIN branch_author_transition_event e ON e.transition_id=t.id "
        "WHERE c.id IS NOT NULL OR e.id IS NOT NULL ORDER BY t.id"
    ).fetchall()
    for row in legacy:
        if row["terminal_kind"] == "finalized" and row["candidate_id"] is None:
            raise RuntimeError(
                f"legacy author transition {row['id']} finalized without a candidate"
            )
        cur = conn.execute(
            "INSERT INTO branch_author_attempt(transition_id,ordinal,dispatch_id,"
            "author_context,author_context_digest,semantic_context_digest,"
            "backend_contract_digest,legacy) VALUES (?,1,NULL,'{}',?,?,?,1)",
            (
                row["id"],
                row["author_context_digest"],
                row["author_context_digest"],
                row["contract_digest"],
            ),
        )
        attempt_id = int(cur.lastrowid)
        if row["candidate_id"] is not None:
            conn.execute(
                "UPDATE branch_author_transition_candidate SET attempt_id=? WHERE id=?",
                (attempt_id, row["candidate_id"]),
            )
            conn.execute(
                "INSERT INTO branch_author_attempt_event(attempt_id,kind,candidate_id,"
                "refusal_id,detail,evidence_digest) VALUES (?,'candidate',?,NULL,'',?)",
                (attempt_id, row["candidate_id"], row["candidate_patch_digest"]),
            )
        elif row["terminal_kind"] == "refused":
            detail = str(row["terminal_detail"])
            conn.execute(
                "INSERT INTO branch_author_attempt_event(attempt_id,kind,candidate_id,"
                "refusal_id,detail,evidence_digest) VALUES (?,'refused',NULL,?,?,?)",
                (
                    attempt_id,
                    row["refusal_id"],
                    detail,
                    hashlib.sha256(detail.encode("utf-8")).hexdigest(),
                ),
            )
        if row["authoring_id"] is not None:
            conn.execute(
                "UPDATE branch_authoring SET author_attempt_id=? WHERE id=?",
                (attempt_id, row["authoring_id"]),
            )
    for statement in _AUTHOR_ATTEMPT_SCHEMA[2:]:
        conn.execute(statement)
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS branch_author_transition_candidate_immutable "
        "BEFORE UPDATE ON branch_author_transition_candidate BEGIN SELECT "
        "RAISE(ABORT, 'branch_author_transition_candidate rows are immutable'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS branch_authoring_immutable "
        "BEFORE UPDATE ON branch_authoring BEGIN SELECT "
        "RAISE(ABORT, 'branch_authoring rows are immutable'); END"
    )


def _ensure_author_transition_schema(conn) -> None:
    """Install the initial-author write-ahead ledger in one transaction."""
    version = _author_transition_schema_version(conn)
    if version == _AUTHOR_TRANSITION_SCHEMA_VERSION:
        return
    if version > _AUTHOR_TRANSITION_SCHEMA_VERSION:
        raise RuntimeError(
            "branch-author transition schema is newer than this program: "
            f"{version} > {_AUTHOR_TRANSITION_SCHEMA_VERSION}"
        )
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        version = _author_transition_schema_version(conn)
        if version == _AUTHOR_TRANSITION_SCHEMA_VERSION:
            if owns_transaction:
                conn.commit()
            return
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fix_branch_schema_version ("
            "component TEXT PRIMARY KEY,version INTEGER NOT NULL CHECK(version >= 1),"
            "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        for statement in _AUTHOR_TRANSITION_SCHEMA:
            conn.execute(statement)
        if version < 2:
            _migrate_author_transition_v1_to_v2(conn)
        for statement in _AUTHOR_ATTEMPT_SCHEMA:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO fix_branch_schema_version(component,version,applied_at) "
            "VALUES (?,?,datetime('now')) ON CONFLICT(component) DO UPDATE SET "
            "version=excluded.version,applied_at=excluded.applied_at",
            (_AUTHOR_TRANSITION_SCHEMA_COMPONENT, _AUTHOR_TRANSITION_SCHEMA_VERSION),
        )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def _author_transition_locked(conn, *, repo_path: str, branch_name: str) -> dict | None:
    row = conn.execute(
        "SELECT t.*,c.id AS candidate_id,c.head_sha AS candidate_head_sha,"
        "c.patch_digest AS candidate_patch_digest,"
        "c.attempt_id AS candidate_attempt_id,"
        "e.kind AS terminal_kind,e.fix_branch_id,e.authoring_id,"
        "e.refusal_id,e.detail AS terminal_detail "
        "FROM branch_author_transition t "
        "LEFT JOIN branch_author_transition_candidate c ON c.transition_id=t.id "
        "LEFT JOIN branch_author_transition_event e ON e.transition_id=t.id "
        "WHERE t.repo_path=? AND t.branch_name=?",
        (repo_path, branch_name),
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    try:
        result["workorder_files"] = canonical_workorder_files(
            json.loads(result["workorder_files"])
        )
        result["provenance"] = json.loads(result["provenance"])
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AuthoringError(
            f"prepared author transition {result['id']} has invalid JSON provenance"
        ) from exc
    return result


def get_author_transition(repo_path: str, branch_name: str) -> dict | None:
    """Return the immutable initial-author transition for a branch, if any."""
    repo_path = str(Path(repo_path).resolve())
    with dbutil.connect() as conn:
        _ensure_author_transition_schema(conn)
        return _author_transition_locked(
            conn, repo_path=repo_path, branch_name=branch_name
        )


def _author_anchor_ref(contract_digest: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", contract_digest):
        raise ValueError("author contract digest must be 64 lowercase hex")
    return f"refs/data-tournaments/author-prepared/{contract_digest}"


def _author_worktree_path(contract_digest: str) -> Path:
    return dbutil.data_home() / "author-worktrees" / contract_digest


@contextmanager
def _author_transition_lock(contract_digest: str):
    lock_dir = dbutil.data_home() / "author-transition-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / f"{contract_digest}.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def init() -> None:
    """Apply the shared schema plus the work_type_refusal ledger. Idempotent."""
    from bin import catalog

    catalog.init()
    with dbutil.connect() as conn:
        conn.executescript(_WORK_TYPE_REFUSAL_DDL)
        fix_branches._ensure_repair_transition_schema(conn)
        _ensure_author_transition_schema(conn)
        conn.commit()


def _record_refusal(
    work_type: str,
    *,
    workorder_ref: str = "",
    repo_path: str = "",
    branch_name: str = "",
    detail: str = "",
) -> int:
    """Append the routing decision so a refused item is visible as work for a person."""
    with dbutil.connect() as conn:
        conn.executescript(_WORK_TYPE_REFUSAL_DDL)
        cur = conn.execute(
            "INSERT INTO work_type_refusal(workorder_ref, work_type, "
            "repo_path, branch_name, disposition, detail) "
            "VALUES (?, ?, ?, ?, 'route-to-human', ?)",
            (workorder_ref or None, work_type, repo_path, branch_name, detail),
        )
        conn.commit()
        return cur.lastrowid


def route_to_human(work_type: str, **kw) -> int:
    """Record the item as a person's task without asking a backend (same keywords as _record_refusal); lands in the same ledger ``refusals()`` reads (bin/dispatch.py decides before authoring)."""
    kw["detail"] = kw.get("detail") or "routed to a human by the caller"
    return _record_refusal(str(work_type), **kw)


def refusals(workorder_ref: str | None = None) -> list[dict]:
    """Work orders refused by work-type routing, newest last."""
    with dbutil.connect() as conn:
        conn.executescript(_WORK_TYPE_REFUSAL_DDL)
        rows = conn.execute(
            "SELECT * FROM work_type_refusal WHERE ? IS NULL OR workorder_ref=? "
            "ORDER BY id",
            (workorder_ref, workorder_ref),
        ).fetchall()
    return [dict(r) for r in rows]


def _route_or_refuse(
    work_type: str | None,
    *,
    workorder_ref: str | None,
    repo_path: str = "",
    branch_name: str = "",
) -> None:
    """Raise NotAuthorable (recording it first) unless a backend may try."""
    if is_authorable(work_type):
        return
    refusal_id = _record_refusal(
        str(work_type),
        workorder_ref=workorder_ref or "",
        repo_path=repo_path,
        branch_name=branch_name,
        detail="human task" if work_type in WORK_TYPES else "unknown work type",
    )
    raise NotAuthorable(str(work_type), workorder_ref or "", refusal_id=refusal_id)


def _git_env() -> dict:
    """Hermetic git with a fixed author/committer identity."""
    environment = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR")
        if key in os.environ
    }
    environment.update(
        {
            "HOME": "/nonexistent",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "branch-author",
            "GIT_AUTHOR_EMAIL": "branch-author@data-tournaments.invalid",
            "GIT_COMMITTER_NAME": "branch-author",
            "GIT_COMMITTER_EMAIL": "branch-author@data-tournaments.invalid",
        }
    )
    return environment


def _git(repo_path: str, *args: str) -> str:
    return gitutil.git(
        repo_path,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgSign=false",
        *args,
        env=_git_env(),
    )


_EXECUTABLE_GIT_CONFIG_RE = (
    r"^(include($|\.)|includeif\.|core\."
    r"(fsmonitor|hookspath|attributesfile|alternaterefscommand|worktree)$|"
    r"filter\.|diff\.external$|diff\..*\.(command|textconv)$|"
    r"difftool\..*\.cmd$|merge\..*\.driver$|commit\.gpgsign$|"
    r"gpg\..*\.program$|pager\.)"
)


def _git_dir_for(repo_path: str | Path) -> Path:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--absolute-git-dir"],
            capture_output=True,
            text=True,
            env=_git_env(),
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AuthoringError("cannot resolve trusted repository Git directory") from exc
    if proc.returncode or not proc.stdout.strip():
        raise AuthoringError(
            "cannot resolve trusted repository Git directory: "
            + (proc.stderr.strip() or proc.stdout.strip())
        )
    try:
        return Path(proc.stdout.strip()).resolve(strict=True)
    except OSError as exc:
        raise AuthoringError("trusted repository Git directory does not exist") from exc


def _assert_gitdir_config_safe(gitdir: Path) -> None:
    """Reject effective repo config capable of execution or checkout redirection."""
    try:
        proc = subprocess.run(
            [
                "git",
                f"--git-dir={gitdir}",
                "config",
                "--includes",
                "--name-only",
                "--get-regexp",
                _EXECUTABLE_GIT_CONFIG_RE,
            ],
            capture_output=True,
            text=True,
            env=_git_env(),
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AuthoringError(
            "cannot inspect trusted repository Git configuration"
        ) from exc
    if proc.returncode not in (0, 1):
        raise AuthoringError(
            "cannot inspect trusted repository Git configuration: "
            + (proc.stderr.strip() or proc.stdout.strip())
        )
    dangerous = [line for line in proc.stdout.splitlines() if line.strip()]
    if dangerous:
        raise AuthoringError(
            "trusted repository Git configuration may execute code: "
            + ", ".join(dangerous[:8])
        )


def _assert_repo_checkout_safe(repo_path: str | Path) -> None:
    _assert_gitdir_config_safe(_git_dir_for(repo_path))


_MAX_WORKTREE_GITFILE_BYTES = 4096


def _read_worktree_gitfile(path: Path) -> tuple[tuple[int, int, int, int], bytes]:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = None
    try:
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise AuthoringError("linked worktree .git control file is unsafe") from exc
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise AuthoringError("linked worktree .git control must be a regular file")
        if not 1 <= metadata.st_size <= _MAX_WORKTREE_GITFILE_BYTES:
            raise AuthoringError("linked worktree .git control file is unbounded")
        raw = os.read(descriptor, _MAX_WORKTREE_GITFILE_BYTES + 1)
        if len(raw) != metadata.st_size or os.read(descriptor, 1):
            raise AuthoringError("linked worktree .git control changed while read")
        identity = (
            metadata.st_dev,
            metadata.st_ino,
            stat.S_IFMT(metadata.st_mode) | stat.S_IMODE(metadata.st_mode),
            metadata.st_size,
        )
        return identity, raw
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _capture_worktree_git(worktree: Path, repo_path: str | None = None) -> dict:
    """Capture the trusted linked-worktree gitdir before untrusted authoring starts."""
    gitfile = worktree / ".git"
    identity, raw = _read_worktree_gitfile(gitfile)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuthoringError("linked worktree .git control is not UTF-8") from exc
    if not text.startswith("gitdir: ") or text.count("\n") > 1:
        raise AuthoringError("linked worktree .git control has an unexpected shape")
    named = text.removeprefix("gitdir: ").strip()
    if not named:
        raise AuthoringError("linked worktree .git control has no gitdir")
    gitdir = Path(named)
    if not gitdir.is_absolute():
        gitdir = gitfile.parent / gitdir
    try:
        gitdir = gitdir.resolve(strict=True)
        if repo_path is None:
            common_control = gitdir / "commondir"
            _identity, common_raw = _read_worktree_gitfile(common_control)
            common_named = Path(common_raw.decode("utf-8").strip())
            common = (
                common_named if common_named.is_absolute() else gitdir / common_named
            ).resolve(strict=True)
        else:
            common_named = Path(_git(repo_path, "rev-parse", "--git-common-dir"))
            common = (
                common_named
                if common_named.is_absolute()
                else Path(repo_path) / common_named
            ).resolve(strict=True)
        gitdir.relative_to((common / "worktrees").resolve(strict=True))
    except (OSError, ValueError) as exc:
        raise AuthoringError(
            "linked worktree gitdir is outside the trusted repository"
        ) from exc
    _assert_gitdir_config_safe(gitdir)
    return {
        "path": gitfile,
        "identity": identity,
        "raw": raw,
        "gitdir": gitdir,
        "worktree": worktree,
    }


def _verify_worktree_git(control: dict) -> None:
    identity, raw = _read_worktree_gitfile(control["path"])
    if identity != control["identity"] or raw != control["raw"]:
        raise AuthoringError("backend changed the linked worktree .git control file")
    _assert_gitdir_config_safe(control["gitdir"])


def _worktree_git_argv(control: dict, *args: str) -> list[str]:
    _verify_worktree_git(control)
    return [
        "git",
        "--no-optional-locks",
        f"--git-dir={control['gitdir']}",
        f"--work-tree={control['worktree']}",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]


def _worktree_git(control: dict, *args: str) -> str:
    proc = subprocess.run(
        _worktree_git_argv(control, *args),
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    if proc.returncode:
        raise AuthoringError(
            f"trusted worktree git {' '.join(args)} failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def _already_exists(branch_name: str, repo_path: str) -> AuthoringError:
    return AuthoringError(
        f"branch {branch_name!r} already exists in {repo_path} — authoring never "
        "reuses branch names; pick a fresh one"
    )


# 'git worktree add -b' creates the branch in one atomic ref update; the
# _branch_exists probe before it is only for the readable message, since on
# its own it is a check-then-act race between two dispatchers.
def _branch_exists(repo_path: str, branch_name: str) -> bool:
    try:
        _git(repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}")
    except ValueError:
        return False
    return True


RESERVED_AUTHOR_CONTEXT_KEYS = ("WORKORDER_REF", "BASE_SHA", "BRANCH_NAME")

AUTHOR_CONTEXT_ALLOWLIST = (
    "WORKORDER_LANE_ID",
    "WORKORDER_LANE_WORK_ID",
    "WORKORDER_DOMAIN",
    "WORKORDER_KEY",
    "WORKORDER_ITEM_ID",
    "WORKORDER_POOL_ID",
    "WORKORDER_TITLE",
    "WORKORDER_WORK_TYPE",
    "WORKORDER_RANK",
    "WORKORDER_POINTS",
    "WORKORDER_PLAYED",
    "WORKORDER_DISPATCH_ID",
    "WORKORDER_REPAIR_BRANCH_ID",
    "WORKORDER_REPAIR_VALIDATION_ID",
    "WORKORDER_REPAIR_LOG_DIGEST",
    "WORKORDER_REPAIR_ATTEMPT",
)

MAX_AUTHOR_CONTEXT_ENTRIES = len(AUTHOR_CONTEXT_ALLOWLIST)
MAX_AUTHOR_CONTEXT_VALUE_CHARS = 4096


def _validated_author_context(context: dict | None) -> dict:
    """Allowlisted per-item env for a backend: only variables describing the dispatched
    item, values stringified, capped, and rejected on control characters. Never written
    to branch_authoring.
    """
    if not context:
        return {}
    if not isinstance(context, dict):
        raise AuthoringError(
            f"author_context must be a dict of environment entries, got "
            f"{type(context).__name__}"
        )
    if len(context) > MAX_AUTHOR_CONTEXT_ENTRIES:
        raise AuthoringError(
            f"author_context carries {len(context)} entries; at most "
            f"{MAX_AUTHOR_CONTEXT_ENTRIES} are allowed"
        )
    out: dict[str, str] = {}
    for key, value in context.items():
        name = str(key)
        if name in RESERVED_AUTHOR_CONTEXT_KEYS:
            raise AuthoringError(
                f"author_context key {name!r} is set by the backend itself; "
                f"reserved: {RESERVED_AUTHOR_CONTEXT_KEYS}"
            )
        if name not in AUTHOR_CONTEXT_ALLOWLIST:
            raise AuthoringError(
                f"author_context key {name!r} is not one of "
                f"{AUTHOR_CONTEXT_ALLOWLIST}. "
                "a name-shape check accepts PATH, LD_PRELOAD, GIT_CONFIG_GLOBAL, "
                "GIT_SSH_COMMAND and every other UPPER_SNAKE name, so a caller could "
                "overwrite the hermetic git environment the backend runs under and "
                "redirect a bare argv[0] to a program of its choosing. The allowlist is "
                "the whole set of variables an ITEM is allowed to describe itself with; "
                "anything else is the harness's, not the item's."
            )
        text = "" if value is None else str(value)
        if len(text) > MAX_AUTHOR_CONTEXT_VALUE_CHARS:
            raise AuthoringError(
                f"author_context value for {name!r} is {len(text)} chars, "
                f"over the {MAX_AUTHOR_CONTEXT_VALUE_CHARS} cap"
            )
        bad = [c for c in text if c == "\x7f" or ord(c) < 0x20]
        if bad:
            raise AuthoringError(
                f"author_context value for {name!r} carries the control "
                f"character {bad[0]!r}; an exported variable is one line"
            )
        out[name] = text
    return out


def _write_fixture_beneath(worktree: Path, relpath: str, content: str) -> None:
    """Write one fixture without following a candidate-controlled path component."""
    parts = Path(relpath).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise AuthoringError(f"fixture backend: invalid relpath {relpath!r}")
    if not isinstance(content, str):
        raise AuthoringError(f"fixture backend: content for {relpath!r} must be text")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    file_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        directory_flags |= os.O_NOFOLLOW
        file_flags |= os.O_NOFOLLOW
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(worktree, directory_flags))
        for component in parts[:-1]:
            try:
                os.mkdir(component, 0o755, dir_fd=descriptors[-1])
            except FileExistsError:
                pass
            descriptors.append(
                os.open(component, directory_flags, dir_fd=descriptors[-1])
            )
        target = os.open(parts[-1], file_flags, 0o644, dir_fd=descriptors[-1])
        try:
            view = memoryview(content.encode("utf-8"))
            while view:
                written = os.write(target, view)
                if written < 1:
                    raise OSError("short fixture write")
                view = view[written:]
            os.fsync(target)
        finally:
            os.close(target)
    except OSError as exc:
        raise AuthoringError(
            f"fixture backend: unsafe or unwritable path {relpath!r}"
        ) from exc
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


class FixtureBackend:
    """Writes ``files`` (relpath -> content) into the worktree (the showcase's FIXTURE_AUTOFIX_BACKEND)."""

    name = "fixture"

    def __init__(self, backend_config: dict):
        files = backend_config.get("files")
        if not isinstance(files, dict) or not files:
            raise AuthoringError(
                "fixture backend requires backend_config['files'] = "
                "{relpath: new_content, ...} (non-empty dict)"
            )
        for relpath in files:
            p = Path(relpath)
            if p.is_absolute() or ".." in p.parts:
                raise AuthoringError(
                    f"fixture backend: relpath {relpath!r} escapes the worktree"
                )
        self.files = files
        self.label = str(backend_config.get("label", ""))

    def apply(self, worktree: Path, ctx: dict) -> None:
        for relpath in sorted(self.files):
            _write_fixture_beneath(worktree, relpath, self.files[relpath])

    def provenance(self) -> dict:
        config_json = json.dumps(
            {"files": self.files, "label": self.label},
            sort_keys=True,
            separators=(",", ":"),
        )
        return {
            "backend": self.name,
            "label": self.label,
            "files": sorted(self.files),
            "config_digest": hashlib.sha256(config_json.encode("utf-8")).hexdigest(),
        }


class _AgentOutputLedger:
    """Tee real agent output into the workflow's read-only trajectory."""
    def __init__(self, branch_name, workorder_ref):
        self.branch_name = branch_name
        self.workorder_ref = str(workorder_ref or "")

    def write(self, chunk):
        sys.stderr.write(chunk)
        if chunk:
            with dbutil.connect() as conn:
                conn.execute("INSERT INTO agent_output(branch_name,workorder_ref,body) VALUES (?,?,?)",
                             (self.branch_name, self.workorder_ref, chunk))
                conn.commit()
        return len(chunk)

    def flush(self):
        sys.stderr.flush()


class CommandBackend:
    """Runs ``argv`` in the worktree with WORKORDER_REF / BASE_SHA / BRANCH_NAME in env; nonzero exit -> AuthoringError."""

    name = "command"

    def __init__(self, backend_config: dict):
        argv = backend_config.get("argv")
        if not isinstance(argv, list) or not argv:
            raise AuthoringError(
                "command backend requires backend_config['argv'] = [...] "
                "(non-empty list)"
            )
        self.argv = [str(a) for a in argv]
        self.timeout_s = int(backend_config.get("timeout_s", 300))
        refusal_exit_code = backend_config.get("refusal_exit_code")
        if refusal_exit_code is not None:
            try:
                refusal_exit_code = int(refusal_exit_code)
            except (TypeError, ValueError) as exc:
                raise AuthoringError(
                    "command backend refusal_exit_code must be an integer"
                ) from exc
            if refusal_exit_code < 1 or refusal_exit_code > 255:
                raise AuthoringError(
                    "command backend refusal_exit_code must be between 1 and 255"
                )
        self.refusal_exit_code = refusal_exit_code

    def apply(self, worktree: Path, ctx: dict) -> None:
        env = _git_env()
        env.update(_validated_author_context(ctx.get("author_context")))
        env["WORKORDER_REF"] = str(ctx.get("workorder_ref") or "")
        env["BASE_SHA"] = ctx["base_sha"]
        env["BRANCH_NAME"] = ctx["branch_name"]
        private_refusal = None
        with tempfile.TemporaryDirectory(prefix="campaign-refusal-control-") as root:
            control_path = Path(root) / "result.json"
            nonce = secrets.token_hex(32)
            env[HOST_REFUSAL_CONTROL_ENV] = str(control_path)
            env[HOST_REFUSAL_NONCE_ENV] = nonce
            try:
                returncode, output, timed_out = run_with_live_output(
                    self.argv,
                    cwd=str(worktree),
                    env=env,
                    timeout=self.timeout_s,
                    stream=_AgentOutputLedger(ctx["branch_name"], ctx.get("workorder_ref")),
                    live_limit_bytes=MAX_AGENT_LIVE_BYTES,
                )
            except OSError as exc:
                raise AuthoringError(
                    f"command backend failed to start {self.argv}: {exc}"
                ) from exc
            if returncode == self.refusal_exit_code:
                try:
                    private_refusal = _take_host_refusal(control_path, nonce)
                except ValueError as exc:
                    raise AuthoringError(
                        f"invalid private refusal result: {exc}"
                    ) from exc
        detail = f"\n{output.strip()}" if output.strip() else ""
        if timed_out:
            raise AuthoringError(
                f"command backend timed out after {self.timeout_s}s: {self.argv}"
                f"{detail}"
            )
        if returncode == self.refusal_exit_code:
            assert private_refusal is not None
            raise WorkOrderRefused(private_refusal)
        if returncode != 0:
            raise CommandExecutionError(
                f"command backend exited {returncode}: {self.argv}{detail}"
            )

    def provenance(self) -> dict:
        config = {
            "argv": self.argv,
            "timeout_s": self.timeout_s,
            "refusal_exit_code": self.refusal_exit_code,
        }
        config_json = json.dumps(config, sort_keys=True, separators=(",", ":"))
        return {
            "backend": self.name,
            "argv": self.argv,
            "timeout_s": self.timeout_s,
            "refusal_exit_code": self.refusal_exit_code,
            "config_digest": hashlib.sha256(config_json.encode("utf-8")).hexdigest(),
        }


def _make_backend(backend: str, backend_config: dict):
    if backend == "fixture":
        return FixtureBackend(backend_config or {})
    if backend == "command":
        return CommandBackend(backend_config or {})
    raise AuthoringError(f"unknown backend {backend!r}; expected one of {BACKENDS}")


def _validated_workorder_files(files: object) -> list[str]:
    """Canonical scope or an authoring error before any git mutation."""
    if files is None:
        files = []
    try:
        return canonical_workorder_files(files)
    except ValueError as exc:
        raise AuthoringError(f"invalid WorkOrder.files write scope: {exc}") from exc


def _staged_paths(control: dict, base_sha: str) -> list[str]:
    """Every old/new path between immutable base and index; renames are delete plus add."""
    proc = subprocess.run(
        _worktree_git_argv(
            control,
            "diff",
            "--cached",
            "--name-only",
            "-z",
            "--no-renames",
            base_sha,
            "--",
        ),
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AuthoringError(f"cannot inspect the staged authoring diff: {detail}")
    return [
        raw.decode("utf-8", errors="surrogateescape")
        for raw in proc.stdout.split(b"\0")
        if raw
    ]


def _enforce_write_scope(
    control: dict, *, base_sha: str, backend: str, workorder_files: list[str]
) -> None:
    """Refuse the complete base-to-index patch if a path escapes WorkOrder.files."""
    paths = _staged_paths(control, base_sha)
    outside, _rules = workorder_scope_violations(paths, workorder_files)
    if not outside:
        return
    shown = ", ".join(repr(path) for path in outside[:20])
    more = f" (and {len(outside) - 20} more)" if len(outside) > 20 else ""
    raise AuthoringError(
        f"backend {backend!r} changed paths outside WorkOrder.files write scope: "
        f"{shown}{more}; deletions and both sides of renames are checked"
    )


def _committed_paths(repo_path: str, base_sha: str, head_sha: str) -> list[str]:
    """Every old/new path in a committed cumulative diff, without rename folding."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            repo_path,
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            base_sha,
            head_sha,
            "--",
        ],
        capture_output=True,
        env=_git_env(),
        check=False,
    )
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AuthoringError(f"cannot inspect the committed repair diff: {detail}")
    return [
        raw.decode("utf-8", errors="surrogateescape")
        for raw in proc.stdout.split(b"\0")
        if raw
    ]


def _enforce_committed_write_scope(
    repo_path: str,
    *,
    base_sha: str,
    head_sha: str,
    backend: str,
    workorder_files: list[str],
) -> None:
    paths = _committed_paths(repo_path, base_sha, head_sha)
    outside, _rules = workorder_scope_violations(paths, workorder_files)
    if outside:
        shown = ", ".join(repr(path) for path in outside[:20])
        more = f" (and {len(outside) - 20} more)" if len(outside) > 20 else ""
        raise AuthoringError(
            f"backend {backend!r} changed paths outside WorkOrder.files write scope: "
            f"{shown}{more}; the complete original-base-to-repair patch is checked"
        )


def _original_workorder_scope(fix_branch_id: int) -> list[str]:
    """The immutable WorkOrder scope recorded by the initial authoring."""
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT provenance FROM branch_authoring WHERE fix_branch_id=? "
            "ORDER BY id LIMIT 1",
            (fix_branch_id,),
        ).fetchone()
    if row is None or not row["provenance"]:
        raise AuthoringError(
            f"fix_branch {fix_branch_id} has no original branch_authoring "
            "provenance; refusing to invent a repair write scope"
        )
    try:
        provenance = json.loads(row["provenance"])
        return canonical_workorder_files(provenance["workorder_files"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AuthoringError(
            f"fix_branch {fix_branch_id} has no valid original WorkOrder.files "
            "scope; refusing to broaden it during repair"
        ) from exc


def _repair_authoring(fix_branch_id: int, source_validation_id: int) -> dict | None:
    """The one previously recorded repair for this source validation, if any."""
    matches = []
    for record in get_authoring(fix_branch_id):
        repair = (record.get("provenance") or {}).get("repair") or {}
        if repair.get("source_validation_id") == source_validation_id:
            matches.append(record)
    if len(matches) > 1:
        raise AuthoringError(
            f"source validation {source_validation_id} has {len(matches)} repair "
            "authoring rows; refusing ambiguous append-only provenance"
        )
    return matches[0] if matches else None


def _repair_commit_message(
    fix_branch_id: int,
    source_validation_id: int,
    old_head_sha: str,
    attempt: str,
    contract_digest: str,
) -> str:
    return (
        f"repair fix_branch {fix_branch_id} from validation {source_validation_id}\n\n"
        f"Data-Tournaments-Repair-Branch: {fix_branch_id}\n"
        f"Data-Tournaments-Repair-Validation: {source_validation_id}\n"
        f"Data-Tournaments-Repair-Old-Head: {old_head_sha}\n"
        f"Data-Tournaments-Repair-Attempt: {attempt or '-'}\n"
        f"Data-Tournaments-Repair-Contract: {contract_digest}"
    )


def _is_recoverable_repair_commit(
    repo_path: str,
    head_sha: str,
    *,
    fix_branch_id: int,
    source_validation_id: int,
    old_head_sha: str,
    contract_digest: str,
) -> bool:
    """Prove an unrecorded ref tip is the repair commit from our crash window."""
    parents = _git(repo_path, "rev-list", "--parents", "-n", "1", head_sha).split()
    if parents != [head_sha, old_head_sha]:
        return False
    message = set(_git(repo_path, "show", "-s", "--format=%B", head_sha).splitlines())
    return {
        f"Data-Tournaments-Repair-Branch: {fix_branch_id}",
        f"Data-Tournaments-Repair-Validation: {source_validation_id}",
        f"Data-Tournaments-Repair-Old-Head: {old_head_sha}",
        f"Data-Tournaments-Repair-Contract: {contract_digest}",
    } <= message


def _anchor_prepared_repair_commit(
    repo_path: str,
    candidate_sha: str,
    *,
    fix_branch_id: int,
    source_validation_id: int,
    old_head_sha: str,
    contract_digest: str,
) -> tuple[str, bool]:
    """Make a prepared commit GC-reachable before its DB intent is durable.

    The contract digest names an immutable hidden ref. A retry of the same
    contract adopts the already-anchored commit (which may differ from a newly
    generated candidate only in commit metadata); a collision is accepted only
    after the one-child lineage and exact contract trailer are re-proved.
    """
    anchor_ref = fix_branches.repair_anchor_ref(contract_digest)
    zero_sha = "0" * 40
    with fix_branches.branch_ref_lock(repo_path):
        try:
            anchored_sha = _git(
                repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
            )
            reused = True
        except ValueError:
            try:
                _git(
                    repo_path,
                    "update-ref",
                    anchor_ref,
                    candidate_sha,
                    zero_sha,
                )
                anchored_sha = candidate_sha
                reused = False
            except ValueError as exc:
                anchored_sha = _git(
                    repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
                )
                reused = True
                if anchored_sha == candidate_sha:
                    return anchored_sha, reused
                if not _is_recoverable_repair_commit(
                    repo_path,
                    anchored_sha,
                    fix_branch_id=fix_branch_id,
                    source_validation_id=source_validation_id,
                    old_head_sha=old_head_sha,
                    contract_digest=contract_digest,
                ):
                    raise AuthoringError(
                        f"prepared repair anchor {anchor_ref} was concurrently "
                        "created with a conflicting commit"
                    ) from exc
        if not _is_recoverable_repair_commit(
            repo_path,
            anchored_sha,
            fix_branch_id=fix_branch_id,
            source_validation_id=source_validation_id,
            old_head_sha=old_head_sha,
            contract_digest=contract_digest,
        ):
            raise AuthoringError(
                f"prepared repair anchor {anchor_ref} does not name the exact "
                "one-child trailer-bound contract commit"
            )
        return anchored_sha, reused


def _remove_prepared_repair_anchor(
    repo_path: str, *, contract_digest: str, new_head_sha: str
) -> None:
    """Drop only the exact anchor after DB finalize and main-ref verification."""
    anchor_ref = fix_branches.repair_anchor_ref(contract_digest)
    try:
        anchored_sha = _git(
            repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
        )
    except ValueError:
        return
    if anchored_sha != new_head_sha:
        raise AuthoringError(
            f"prepared repair anchor {anchor_ref} moved to {anchored_sha[:12]}"
        )
    _git(repo_path, "update-ref", "-d", anchor_ref, new_head_sha)


def _repair_provenance(
    *,
    impl,
    validation: dict,
    workorder_files: list[str],
    attempt: str,
) -> dict:
    return {
        **impl.provenance(),
        "workorder_files": workorder_files,
        "repair": {
            "source_validation_id": int(validation["id"]),
            "source_log_digest": validation["log_digest"],
            "old_head_sha": validation["tested_sha"],
            "attempt": attempt,
        },
    }


def _repair_contract_digest(
    *,
    branch: dict,
    validation: dict,
    backend: str,
    impl,
    workorder_files: list[str],
    attempt: str,
) -> str:
    """Bind crash recovery to the canonical backend/provenance request."""
    contract = {
        "schema_version": 1,
        "fix_branch_id": int(branch["id"]),
        "workorder_ref": branch["workorder_ref"],
        "base_sha": branch["base_sha"],
        "backend": backend,
        "provenance": _repair_provenance(
            impl=impl,
            validation=validation,
            workorder_files=workorder_files,
            attempt=attempt,
        ),
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _append_repair_authoring(
    *,
    branch: dict,
    validation: dict,
    head_sha: str,
    patch_digest: str,
    backend: str,
    impl,
    workorder_files: list[str],
    attempt: str,
    repair_provenance: dict | None = None,
    _conn=None,
) -> tuple[int, bool]:
    """Append repair provenance once; return ``(id, reused_existing)``."""
    if repair_provenance is None:
        repair_provenance = _repair_provenance(
            impl=impl,
            validation=validation,
            workorder_files=workorder_files,
            attempt=attempt,
        )
    connection = dbutil.connect() if _conn is None else nullcontext(_conn)
    with connection as conn:
        if _conn is None:
            conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM branch_authoring WHERE fix_branch_id=? ORDER BY id",
            (branch["id"],),
        ).fetchall()
        matching = None
        for row in rows:
            try:
                provenance = json.loads(row["provenance"] or "{}")
            except json.JSONDecodeError:
                continue
            repair = provenance.get("repair") or {}
            if repair.get("source_validation_id") != int(validation["id"]):
                continue
            if (
                row["backend"] != backend
                or row["base_sha"] != branch["base_sha"]
                or row["head_sha"] != head_sha
                or row["patch_digest"] != patch_digest
                or provenance != repair_provenance
            ):
                raise AuthoringError(
                    f"source validation {validation['id']} already has conflicting "
                    "repair provenance"
                )
            if matching is not None:
                raise AuthoringError(
                    f"source validation {validation['id']} has duplicate repair "
                    "authoring rows; refusing ambiguous append-only provenance"
                )
            matching = row
        if matching is not None:
            if _conn is None:
                conn.commit()
            return int(matching["id"]), True
        cur = conn.execute(
            "INSERT INTO branch_authoring(fix_branch_id, backend, "
            "workorder_ref, base_sha, head_sha, patch_digest, provenance) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                branch["id"],
                backend,
                branch["workorder_ref"],
                branch["base_sha"],
                head_sha,
                patch_digest,
                json.dumps(repair_provenance, sort_keys=True, separators=(",", ":")),
            ),
        )
        if _conn is None:
            conn.commit()
        return int(cur.lastrowid), False


def _repair_result(
    *,
    branch: dict,
    validation: dict,
    authoring_id: int,
    head_sha: str,
    patch_digest: str,
    backend: str,
    workorder_files: list[str],
    recovered: bool,
) -> dict:
    return {
        "fix_branch_id": int(branch["id"]),
        "authoring_id": authoring_id,
        "base_sha": branch["base_sha"],
        "old_head_sha": validation["tested_sha"],
        "head_sha": head_sha,
        "patch_digest": patch_digest,
        "backend": backend,
        "workorder_files": workorder_files,
        "source_validation_id": int(validation["id"]),
        "source_log_digest": validation["log_digest"],
        "recovered": recovered,
    }


def _prepared_repair_scope(
    *, branch: dict, validation: dict, transition: dict
) -> list[str]:
    """Validate and return the immutable scope embedded in a prepared repair."""
    if (
        int(transition["fix_branch_id"]) != int(branch["id"])
        or int(transition["source_validation_id"]) != int(validation["id"])
        or transition["base_sha"] != branch["base_sha"]
        or transition["old_head_sha"] != validation["tested_sha"]
        or branch["head_sha"]
        not in (transition["old_head_sha"], transition["new_head_sha"])
    ):
        raise AuthoringError(
            f"prepared repair transition {transition['id']} disagrees with "
            "the immutable branch/validation lineage"
        )
    provenance = transition.get("provenance")
    try:
        scope = canonical_workorder_files(provenance["workorder_files"])
        repair = provenance["repair"]
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} has invalid provenance"
        ) from exc
    if (
        repair.get("source_validation_id") != int(validation["id"])
        or repair.get("source_log_digest") != validation["log_digest"]
        or repair.get("old_head_sha") != validation["tested_sha"]
    ):
        raise AuthoringError(
            f"prepared repair transition {transition['id']} has provenance for "
            "different validation evidence"
        )
    contract = {
        "schema_version": 1,
        "fix_branch_id": int(branch["id"]),
        "workorder_ref": branch["workorder_ref"],
        "base_sha": branch["base_sha"],
        "backend": transition["backend"],
        "provenance": provenance,
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    if digest != transition["contract_digest"]:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} contract digest "
            "does not match its canonical provenance"
        )
    return scope


def _completed_prepared_repair(
    *, branch: dict, validation: dict, transition: dict, scope: list[str]
) -> dict:
    """Return an already-finalized prepared repair after re-proving both stores."""
    if transition["terminal_kind"] != "finalized":
        raise AuthoringError(
            f"repair transition {transition['id']} terminated as "
            f"{transition['terminal_kind']!r}"
        )
    authoring_id = int(transition["terminal_authoring_id"])
    with dbutil.connect() as conn:
        authoring = conn.execute(
            "SELECT * FROM branch_authoring WHERE id=?", (authoring_id,)
        ).fetchone()
    if (
        authoring is None
        or int(authoring["fix_branch_id"]) != int(branch["id"])
        or authoring["backend"] != transition["backend"]
        or authoring["base_sha"] != transition["base_sha"]
        or authoring["head_sha"] != transition["new_head_sha"]
        or authoring["patch_digest"] != transition["patch_digest"]
        or json.loads(authoring["provenance"] or "{}") != transition["provenance"]
    ):
        raise AuthoringError(
            f"finalized repair transition {transition['id']} has divergent "
            "append-only authoring provenance"
        )
    ref_head = _git(
        branch["repo_path"],
        "rev-parse",
        "--verify",
        f"refs/heads/{branch['branch_name']}^{{commit}}",
    )
    if (
        branch["head_sha"] != transition["new_head_sha"]
        or branch["patch_digest"] != transition["patch_digest"]
        or ref_head != transition["new_head_sha"]
    ):
        raise AuthoringError(
            f"finalized repair transition {transition['id']} no longer matches "
            "the branch registry and Git ref"
        )
    with fix_branches.branch_ref_lock(branch["repo_path"]):
        _remove_prepared_repair_anchor(
            branch["repo_path"],
            contract_digest=transition["contract_digest"],
            new_head_sha=transition["new_head_sha"],
        )
    return _repair_result(
        branch=branch,
        validation=validation,
        authoring_id=authoring_id,
        head_sha=transition["new_head_sha"],
        patch_digest=transition["patch_digest"],
        backend=transition["backend"],
        workorder_files=scope,
        recovered=True,
    )


def _complete_prepared_repair(
    *, branch: dict, validation: dict, transition: dict, prepared_here: bool
) -> dict:
    """Finalize or recover exactly the durable pre-CAS repair contract."""
    scope = _prepared_repair_scope(
        branch=branch, validation=validation, transition=transition
    )
    original_scope = _original_workorder_scope(int(branch["id"]))
    if scope != original_scope:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} scope {scope!r} "
            f"does not match original immutable scope {original_scope!r}"
        )
    if transition["terminal_kind"] is not None:
        return _completed_prepared_repair(
            branch=branch, validation=validation, transition=transition, scope=scope
        )
    repo_path = branch["repo_path"]
    new_head_sha = transition["new_head_sha"]
    anchor_ref = fix_branches.repair_anchor_ref(transition["contract_digest"])
    try:
        anchor_head = _git(
            repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
        )
    except ValueError as exc:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} lost its Git anchor"
        ) from exc
    if anchor_head != new_head_sha:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} anchor moved to "
            f"{anchor_head[:12]}"
        )
    old_head_sha = transition["old_head_sha"]
    branch_ref = f"refs/heads/{branch['branch_name']}"
    if not _is_recoverable_repair_commit(
        repo_path,
        new_head_sha,
        fix_branch_id=int(branch["id"]),
        source_validation_id=int(validation["id"]),
        old_head_sha=old_head_sha,
        contract_digest=transition["contract_digest"],
    ):
        raise AuthoringError(
            f"prepared repair transition {transition['id']} does not name its "
            "trailer-bound one-child commit"
        )
    if not _committed_paths(repo_path, old_head_sha, new_head_sha):
        raise AuthoringError("prepared repair commit has an EMPTY incremental diff")
    actual_digest = fix_branches._patch_digest(
        repo_path, branch["base_sha"], new_head_sha
    )
    if actual_digest != transition["patch_digest"]:
        raise AuthoringError(
            f"prepared repair transition {transition['id']} patch digest "
            "does not match Git"
        )
    _enforce_committed_write_scope(
        repo_path,
        base_sha=branch["base_sha"],
        head_sha=new_head_sha,
        backend=transition["backend"],
        workorder_files=scope,
    )

    with dbutil.connect(immediate=True) as conn:
        fix_branches._ensure_repair_transition_schema(conn)
        fresh = fix_branches._repair_transition_locked(
            conn, transition_id=int(transition["id"])
        )
        if fresh is None:
            raise AuthoringError(
                f"prepared repair transition {transition['id']} disappeared"
            )
        if fresh["terminal_kind"] is not None:
            conn.commit()
            current = fix_branches.get_branch(int(branch["id"]))
            return _completed_prepared_repair(
                branch=current,
                validation=validation,
                transition=fresh,
                scope=scope,
            )
        with fix_branches.branch_ref_lock(repo_path):
            try:
                advanced = fix_branches._advance_failed_head_locked(
                    conn,
                    int(branch["id"]),
                    source_validation_id=int(validation["id"]),
                    expected_old_sha=old_head_sha,
                    new_head_sha=new_head_sha,
                    repair_transition_id=int(fresh["id"]),
                )
            except ValueError as exc:
                raise AuthoringError(str(exc)) from exc
            authoring_id, reused_authoring = _append_repair_authoring(
                branch=branch,
                validation=validation,
                head_sha=new_head_sha,
                patch_digest=fresh["patch_digest"],
                backend=fresh["backend"],
                impl=None,
                workorder_files=scope,
                attempt=(fresh["provenance"].get("repair") or {}).get("attempt", ""),
                repair_provenance=fresh["provenance"],
                _conn=conn,
            )
            reused_terminal = fix_branches._finalize_repair_transition_locked(
                conn, int(fresh["id"]), authoring_id=authoring_id
            )
            actual = _git(
                repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}"
            )
            if actual != new_head_sha:
                raise AuthoringError(
                    f"registered ref moved to {actual[:12]} before repair "
                    f"transaction could commit prepared head {new_head_sha[:12]}"
                )
            conn.commit()
            committed = _git(
                repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}"
            )
            if committed != new_head_sha:
                raise AuthoringError(
                    f"non-cooperating external writer moved registered ref to "
                    f"{committed[:12]} immediately after prepared repair commit"
                )
            _remove_prepared_repair_anchor(
                repo_path,
                contract_digest=fresh["contract_digest"],
                new_head_sha=new_head_sha,
            )
    return _repair_result(
        branch=branch,
        validation=validation,
        authoring_id=authoring_id,
        head_sha=new_head_sha,
        patch_digest=advanced["patch_digest"],
        backend=fresh["backend"],
        workorder_files=scope,
        recovered=(
            not prepared_here
            or advanced["ref_recovered"]
            or reused_authoring
            or reused_terminal
        ),
    )


def _author_contract(
    *,
    repo_path: str,
    branch_name: str,
    base_ref: str,
    base_sha: str,
    backend: str,
    requested_workorder_ref: str | None,
    stored_workorder_ref: str | None,
    finding: int | None,
    allow_unresolved: bool,
    work_type: str | None,
    workorder_files: list[str],
    provenance: dict,
    author_context_digest: str,
    contract_version: int = 2,
) -> tuple[dict, str]:
    contract = {
        "schema_version": contract_version,
        "repo_path": repo_path,
        "branch_name": branch_name,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "backend": backend,
        "requested_workorder_ref": requested_workorder_ref,
        "stored_workorder_ref": stored_workorder_ref,
        "finding_id": finding,
        "allow_unresolved": bool(allow_unresolved),
        "work_type": work_type or "",
        "workorder_files": workorder_files,
        "provenance": provenance,
        "author_context_digest": author_context_digest,
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return contract, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _prepare_author_transition(
    *,
    repo_path: str,
    branch_name: str,
    base_ref: str,
    backend: str,
    requested_workorder_ref: str | None,
    finding: int | None,
    allow_unresolved: bool,
    work_type: str | None,
    workorder_files: list[str],
    provenance: dict,
    semantic_context_digest: str,
    full_context_digest: str,
) -> dict:
    """Write the complete immutable author contract before publishing work."""
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        with fix_branches.branch_ref_lock(repo_path):
            existing = _author_transition_locked(
                conn, repo_path=repo_path, branch_name=branch_name
            )
            if existing is not None:
                expected_context_digest = (
                    full_context_digest
                    if int(existing["contract_version"]) == 1
                    else semantic_context_digest
                )
                direct = {
                    "base_ref": base_ref,
                    "backend": backend,
                    "requested_workorder_ref": requested_workorder_ref,
                    "finding_id": finding,
                    "allow_unresolved": int(bool(allow_unresolved)),
                    "work_type": work_type or "",
                    "workorder_files": workorder_files,
                    "provenance": provenance,
                    "author_context_digest": expected_context_digest,
                }
                for key, expected in direct.items():
                    if existing[key] != expected:
                        raise AuthoringError(
                            f"branch {branch_name!r} already has a different "
                            f"immutable author contract ({key})"
                        )
                _contract, digest = _author_contract(
                    repo_path=repo_path,
                    branch_name=branch_name,
                    base_ref=base_ref,
                    base_sha=existing["base_sha"],
                    backend=backend,
                    requested_workorder_ref=requested_workorder_ref,
                    stored_workorder_ref=existing["stored_workorder_ref"],
                    finding=finding,
                    allow_unresolved=allow_unresolved,
                    work_type=work_type,
                    workorder_files=workorder_files,
                    provenance=provenance,
                    author_context_digest=expected_context_digest,
                    contract_version=int(existing["contract_version"]),
                )
                if digest != existing["contract_digest"]:
                    raise AuthoringError(
                        f"prepared author transition {existing['id']} has an "
                        "invalid contract digest"
                    )
                conn.commit()
                existing["_created_here"] = False
                return existing

            branch_ref = f"refs/heads/{branch_name}"
            if _branch_exists(repo_path, branch_name):
                raise _already_exists(branch_name, repo_path)
            base_sha = _git(
                repo_path, "rev-parse", "--verify", f"{base_ref}^{{commit}}"
            )
            stored_ref = fix_branches._resolve_lineage(
                conn,
                workorder_ref=requested_workorder_ref,
                finding=finding,
                allow_unresolved=allow_unresolved,
            )
            _contract, digest = _author_contract(
                repo_path=repo_path,
                branch_name=branch_name,
                base_ref=base_ref,
                base_sha=base_sha,
                backend=backend,
                requested_workorder_ref=requested_workorder_ref,
                stored_workorder_ref=stored_ref,
                finding=finding,
                allow_unresolved=allow_unresolved,
                work_type=work_type,
                workorder_files=workorder_files,
                provenance=provenance,
                author_context_digest=semantic_context_digest,
            )
            cur = conn.execute(
                "INSERT INTO branch_author_transition("
                "repo_path,branch_name,base_ref,base_sha,backend,"
                "requested_workorder_ref,stored_workorder_ref,finding_id,"
                "allow_unresolved,work_type,workorder_files,provenance,"
                "author_context_digest,contract_digest,contract_version) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,2)",
                (
                    repo_path,
                    branch_name,
                    base_ref,
                    base_sha,
                    backend,
                    requested_workorder_ref,
                    stored_ref,
                    finding,
                    int(bool(allow_unresolved)),
                    work_type or "",
                    json.dumps(workorder_files, separators=(",", ":")),
                    json.dumps(provenance, sort_keys=True, separators=(",", ":")),
                    semantic_context_digest,
                    digest,
                ),
            )
            if _branch_exists(repo_path, branch_name):
                raise AuthoringError(
                    f"branch {branch_ref!r} appeared while its author contract "
                    "was being prepared"
                )
            transition = _author_transition_locked(
                conn, repo_path=repo_path, branch_name=branch_name
            )
            assert transition is not None and int(transition["id"]) == cur.lastrowid
            conn.commit()
            transition["_created_here"] = True
            return transition


def _author_commit_message(transition: dict, attempt: dict) -> str:
    return (
        f"authored by {transition['backend']} for "
        f"{transition['stored_workorder_ref'] or '(no workorder)'}\n\n"
        f"Data-Tournaments-Author-Base: {transition['base_sha']}\n"
        f"Data-Tournaments-Author-Contract: {transition['contract_digest']}\n"
        f"Data-Tournaments-Author-Attempt: {attempt['id']}:"
        f"{attempt['author_context_digest']}"
    )


def _verify_author_candidate(
    repo_path: str, transition: dict, attempt: dict | None, head_sha: str
) -> str:
    parents = _git(repo_path, "rev-list", "--parents", "-n", "1", head_sha).split()
    if parents != [head_sha, transition["base_sha"]]:
        raise AuthoringError(
            f"prepared author candidate {head_sha[:12]} is not exactly one child "
            f"of base {transition['base_sha'][:12]}"
        )
    message = set(_git(repo_path, "show", "-s", "--format=%B", head_sha).splitlines())
    required = {
        f"Data-Tournaments-Author-Base: {transition['base_sha']}",
        f"Data-Tournaments-Author-Contract: {transition['contract_digest']}",
    }
    if int(transition["contract_version"]) >= 2:
        if attempt is None:
            raise AuthoringError("v2 author candidate requires a producing attempt")
        required.add(
            f"Data-Tournaments-Author-Attempt: {attempt['id']}:"
            f"{attempt['author_context_digest']}"
        )
    if not required <= message:
        raise AuthoringError("prepared author candidate lacks its contract trailers")
    if not _committed_paths(repo_path, transition["base_sha"], head_sha):
        raise AuthoringError("prepared author candidate has an EMPTY diff")
    _enforce_committed_write_scope(
        repo_path,
        base_sha=transition["base_sha"],
        head_sha=head_sha,
        backend=transition["backend"],
        workorder_files=transition["workorder_files"],
    )
    return fix_branches._patch_digest(repo_path, transition["base_sha"], head_sha)


def _anchor_prepared_author_commit(
    repo_path: str, transition: dict, head_sha: str
) -> None:
    anchor_ref = _author_anchor_ref(transition["contract_digest"])
    with fix_branches.branch_ref_lock(repo_path):
        try:
            anchored = _git(
                repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
            )
        except ValueError:
            anchored = None
        if anchored is None:
            _git(repo_path, "update-ref", anchor_ref, head_sha, "0" * 40)
        elif anchored != head_sha:
            raise AuthoringError(
                f"prepared author anchor moved to {anchored[:12]} instead of "
                f"{head_sha[:12]}"
            )


def _record_author_candidate(transition: dict, attempt: dict, head_sha: str) -> dict:
    repo_path = transition["repo_path"]
    patch_digest = _verify_author_candidate(repo_path, transition, attempt, head_sha)
    anchor_ref = _author_anchor_ref(transition["contract_digest"])
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        with fix_branches.branch_ref_lock(repo_path):
            fresh = _author_transition_locked(
                conn, repo_path=repo_path, branch_name=transition["branch_name"]
            )
            if (
                fresh is None
                or fresh["contract_digest"] != transition["contract_digest"]
            ):
                raise AuthoringError("prepared author contract disappeared or changed")
            fresh_attempt = _author_attempt_locked(
                conn, int(fresh["id"]), attempt_id=int(attempt["id"])
            )
            if fresh_attempt is None or int(fresh_attempt["transition_id"]) != int(
                fresh["id"]
            ):
                raise AuthoringError("producing author attempt disappeared or changed")
            if fresh["candidate_head_sha"] is not None:
                if (
                    fresh["candidate_head_sha"] != head_sha
                    or fresh["candidate_patch_digest"] != patch_digest
                    or int(fresh["candidate_attempt_id"]) != int(attempt["id"])
                    or fresh_attempt["terminal_kind"] != "candidate"
                    or int(fresh_attempt["candidate_id"]) != int(fresh["candidate_id"])
                ):
                    raise AuthoringError(
                        "prepared author contract already names a different candidate"
                    )
                conn.commit()
                return fresh
            if fresh_attempt["terminal_kind"] is not None:
                raise AuthoringError(
                    f"author attempt {attempt['id']} already terminated as "
                    f"{fresh_attempt['terminal_kind']}"
                )
            if (
                _git(repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}")
                != head_sha
            ):
                raise AuthoringError("prepared author anchor does not name candidate")
            cur = conn.execute(
                "INSERT INTO branch_author_transition_candidate("
                "transition_id,attempt_id,head_sha,patch_digest) VALUES (?,?,?,?)",
                (int(fresh["id"]), int(attempt["id"]), head_sha, patch_digest),
            )
            conn.execute(
                "INSERT INTO branch_author_attempt_event(attempt_id,kind,candidate_id,"
                "refusal_id,detail,evidence_digest) VALUES (?,'candidate',?,NULL,'',?)",
                (int(attempt["id"]), int(cur.lastrowid), patch_digest),
            )
            if (
                _git(repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}")
                != head_sha
            ):
                raise AuthoringError(
                    "prepared author anchor moved before candidate record committed"
                )
            result = _author_transition_locked(
                conn, repo_path=repo_path, branch_name=transition["branch_name"]
            )
            assert result is not None
            conn.commit()
            return result


def _cleanup_author_worktree(repo_path: str, worktree: Path) -> None:
    with fix_branches.branch_ref_lock(repo_path):
        with suppress(ValueError):
            _git(repo_path, "worktree", "remove", "--force", str(worktree))
        shutil.rmtree(worktree, ignore_errors=True)
        with suppress(ValueError):
            _git(repo_path, "worktree", "prune", "--expire=now")


def _candidate_from_durable_state(transition: dict, attempt: dict) -> dict | None:
    """Recover a candidate from DB, its hidden anchor, or a crashed worktree."""
    if transition["candidate_head_sha"] is not None:
        head_sha = transition["candidate_head_sha"]
        if int(transition["candidate_attempt_id"]) != int(attempt["id"]):
            raise AuthoringError(
                "durable candidate names a different producing attempt"
            )
        _verify_author_candidate(
            transition["repo_path"],
            transition,
            attempt,
            transition["candidate_head_sha"],
        )
        worktree = _author_worktree_path(transition["contract_digest"])
        if worktree.exists():
            control = _capture_worktree_git(worktree, transition["repo_path"])
            worktree_head = _worktree_git(control, "rev-parse", "HEAD")
            if worktree_head != head_sha:
                raise AuthoringError(
                    f"durable candidate {head_sha[:12]} has a worktree at "
                    f"different head {worktree_head[:12]}; preserving it"
                )
            _cleanup_author_worktree(transition["repo_path"], worktree)
        return transition
    repo_path = transition["repo_path"]
    anchor_ref = _author_anchor_ref(transition["contract_digest"])
    try:
        anchored = _git(repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}")
    except ValueError:
        anchored = None
    if anchored is not None:
        _verify_author_candidate(repo_path, transition, attempt, anchored)
        recorded = _record_author_candidate(transition, attempt, anchored)
        worktree = _author_worktree_path(transition["contract_digest"])
        if worktree.exists():
            _cleanup_author_worktree(repo_path, worktree)
        return recorded
    worktree = _author_worktree_path(transition["contract_digest"])
    if not worktree.exists():
        return None
    control = _capture_worktree_git(worktree, repo_path)
    head_sha = _worktree_git(control, "rev-parse", "HEAD")
    if head_sha == transition["base_sha"]:
        return None
    _verify_author_candidate(repo_path, transition, attempt, head_sha)
    _anchor_prepared_author_commit(repo_path, transition, head_sha)
    recorded = _record_author_candidate(transition, attempt, head_sha)
    _cleanup_author_worktree(repo_path, worktree)
    return recorded


def _authoring_provenance(transition: dict, attempt: dict) -> dict:
    if attempt["legacy"]:
        return transition["provenance"]
    return {
        **transition["provenance"],
        "author_attempt": {
            "id": int(attempt["id"]),
            "ordinal": int(attempt["ordinal"]),
            "dispatch_id": attempt["dispatch_id"],
            "author_context_digest": attempt["author_context_digest"],
        },
    }


def _insert_initial_authoring_locked(
    conn, transition: dict, attempt: dict, fix_branch_id: int
) -> int:
    provenance = _authoring_provenance(transition, attempt)
    cur = conn.execute(
        "INSERT INTO branch_authoring(fix_branch_id,backend,workorder_ref,"
        "base_sha,head_sha,patch_digest,provenance,author_attempt_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            fix_branch_id,
            transition["backend"],
            transition["stored_workorder_ref"],
            transition["base_sha"],
            transition["candidate_head_sha"],
            transition["candidate_patch_digest"],
            json.dumps(provenance, sort_keys=True, separators=(",", ":")),
            int(attempt["id"]),
        ),
    )
    return int(cur.lastrowid)


def _record_author_refusal(transition: dict, attempt: dict, detail: str) -> int:
    reason = normalise_work_order_refusal_reason(detail)
    evidence_digest = hashlib.sha256(reason.encode("utf-8")).hexdigest()
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        fresh = _author_transition_locked(
            conn,
            repo_path=transition["repo_path"],
            branch_name=transition["branch_name"],
        )
        if fresh is None or fresh["contract_digest"] != transition["contract_digest"]:
            raise AuthoringError("prepared author contract disappeared before refusal")
        fresh_attempt = _author_attempt_locked(
            conn, int(fresh["id"]), attempt_id=int(attempt["id"])
        )
        if fresh_attempt is None:
            raise AuthoringError("author attempt disappeared before refusal")
        if fresh["terminal_kind"] == "refused":
            if (
                fresh_attempt["terminal_kind"] != "refused"
                or int(fresh_attempt["refusal_id"]) != int(fresh["refusal_id"])
                or fresh_attempt["terminal_detail"] != reason
                or fresh_attempt["evidence_digest"] != evidence_digest
            ):
                raise AuthoringError(
                    "refused transition has divergent attempt evidence"
                )
            conn.commit()
            return int(fresh["refusal_id"])
        if (
            fresh["terminal_kind"] is not None
            or fresh["candidate_head_sha"] is not None
            or fresh_attempt["terminal_kind"] is not None
        ):
            raise AuthoringError(
                "cannot record a work-order refusal after an author candidate"
            )
        cur = conn.execute(
            "INSERT INTO work_type_refusal(workorder_ref,work_type,repo_path,"
            "branch_name,disposition,detail) VALUES (?,?,?,?, 'route-to-human',?)",
            (
                fresh["stored_workorder_ref"],
                fresh["work_type"] or "undeclared",
                fresh["repo_path"],
                fresh["branch_name"],
                f"backend refuted the work-order contract: {reason}",
            ),
        )
        refusal_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO branch_author_attempt_event(attempt_id,kind,candidate_id,"
            "refusal_id,detail,evidence_digest) VALUES (?,'refused',NULL,?,?,?)",
            (int(attempt["id"]), refusal_id, reason, evidence_digest),
        )
        conn.execute(
            "INSERT INTO branch_author_transition_event(transition_id,kind,"
            "fix_branch_id,authoring_id,refusal_id,detail) "
            "VALUES (?,'refused',NULL,NULL,?,?)",
            (int(fresh["id"]), refusal_id, reason),
        )
        projected = _author_attempt_locked(
            conn, int(fresh["id"]), attempt_id=int(attempt["id"])
        )
        if (
            projected is None
            or projected["terminal_kind"] != "refused"
            or projected["evidence_digest"] != evidence_digest
        ):
            raise AuthoringError("refusal attempt did not project exactly")
        conn.commit()
        return refusal_id


def _author_result(transition: dict, attempt: dict, *, recovered: bool) -> dict:
    result = {
        "fix_branch_id": int(transition["fix_branch_id"]),
        "authoring_id": int(transition["authoring_id"]),
        "base_sha": transition["base_sha"],
        "head_sha": transition["candidate_head_sha"],
        "patch_digest": transition["candidate_patch_digest"],
        "backend": transition["backend"],
        "workorder_files": transition["workorder_files"],
        "recovered": recovered,
        "author_attempt_id": int(attempt["id"]),
        "author_attempt_ordinal": int(attempt["ordinal"]),
        "author_dispatch_id": attempt["dispatch_id"],
        "author_context_digest": attempt["author_context_digest"],
    }
    return result


def _assert_completed_author_locked(conn, transition: dict) -> None:
    """Re-prove the terminal event's exact registry and provenance bindings."""
    if not conn.in_transaction:
        raise AuthoringError(
            "completed author verification requires an active transaction"
        )
    if transition["terminal_kind"] != "finalized":
        raise AuthoringError(
            f"author transition {transition['id']} terminated as "
            f"{transition['terminal_kind']!r}"
        )
    attempt = _author_attempt_locked(
        conn,
        int(transition["id"]),
        attempt_id=int(transition["candidate_attempt_id"]),
    )
    if (
        attempt is None
        or attempt["terminal_kind"] != "candidate"
        or int(attempt["candidate_id"]) != int(transition["candidate_id"])
    ):
        raise AuthoringError(
            "finalized author transition has divergent attempt evidence"
        )
    branch = conn.execute(
        "SELECT * FROM fix_branch WHERE id=?", (transition["fix_branch_id"],)
    ).fetchone()
    authoring = conn.execute(
        "SELECT * FROM branch_authoring WHERE id=?", (transition["authoring_id"],)
    ).fetchone()
    expected_branch = (
        transition["repo_path"],
        transition["branch_name"],
        transition["base_sha"],
        transition["candidate_head_sha"],
        transition["candidate_patch_digest"],
        transition["finding_id"],
        transition["stored_workorder_ref"],
    )
    if (
        branch is None
        or tuple(
            branch[key]
            for key in (
                "repo_path",
                "branch_name",
                "base_sha",
                "head_sha",
                "patch_digest",
                "finding_id",
                "workorder_ref",
            )
        )
        != expected_branch
    ):
        raise AuthoringError(
            "finalized author transition has divergent branch registry"
        )
    if (
        authoring is None
        or int(authoring["fix_branch_id"]) != int(transition["fix_branch_id"])
        or authoring["backend"] != transition["backend"]
        or authoring["workorder_ref"] != transition["stored_workorder_ref"]
        or authoring["base_sha"] != transition["base_sha"]
        or authoring["head_sha"] != transition["candidate_head_sha"]
        or authoring["patch_digest"] != transition["candidate_patch_digest"]
        or int(authoring["author_attempt_id"]) != int(attempt["id"])
        or json.loads(authoring["provenance"] or "{}")
        != _authoring_provenance(transition, attempt)
    ):
        raise AuthoringError("finalized author transition has divergent provenance")


def _complete_author_transition(transition: dict, *, prepared_here: bool) -> dict:
    if transition["candidate_head_sha"] is None:
        raise AuthoringError("prepared author transition has no candidate")
    repo_path = transition["repo_path"]
    head_sha = transition["candidate_head_sha"]
    attempt = get_author_attempt(int(transition["candidate_attempt_id"]))
    if int(attempt["transition_id"]) != int(transition["id"]):
        raise AuthoringError("candidate attempt belongs to another transition")
    patch_digest = _verify_author_candidate(repo_path, transition, attempt, head_sha)
    if patch_digest != transition["candidate_patch_digest"]:
        raise AuthoringError("prepared author candidate patch digest changed")
    anchor_ref = _author_anchor_ref(transition["contract_digest"])
    branch_ref = f"refs/heads/{transition['branch_name']}"
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        fresh = _author_transition_locked(
            conn, repo_path=repo_path, branch_name=transition["branch_name"]
        )
        if fresh is None:
            raise AuthoringError("prepared author transition disappeared")
        if fresh["terminal_kind"] is not None:
            _assert_completed_author_locked(conn, fresh)
            conn.commit()
            completed = fresh
        else:
            with fix_branches.branch_ref_lock(repo_path):
                if (
                    _git(repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}")
                    != head_sha
                ):
                    raise AuthoringError(
                        "prepared author transition lost its Git anchor"
                    )
                try:
                    live = _git(
                        repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}"
                    )
                except ValueError:
                    live = None
                recovered_ref = live == head_sha
                if live is None:
                    _git(repo_path, "update-ref", branch_ref, head_sha, "0" * 40)
                elif live != head_sha:
                    raise AuthoringError(
                        f"target branch appeared at {live[:12]} instead of prepared "
                        f"head {head_sha[:12]}"
                    )
                fix_branch_id = fix_branches._insert_branch_locked(
                    conn,
                    repo_path=repo_path,
                    branch_name=transition["branch_name"],
                    base_sha=transition["base_sha"],
                    head_sha=head_sha,
                    finding=transition["finding_id"],
                    stored_ref=transition["stored_workorder_ref"],
                )
                fresh_attempt = _author_attempt_locked(
                    conn, int(fresh["id"]), attempt_id=int(attempt["id"])
                )
                assert fresh_attempt is not None
                authoring_id = _insert_initial_authoring_locked(
                    conn, fresh, fresh_attempt, fix_branch_id
                )
                conn.execute(
                    "INSERT INTO branch_author_transition_event("
                    "transition_id,kind,fix_branch_id,authoring_id) "
                    "VALUES (?,'finalized',?,?)",
                    (int(fresh["id"]), fix_branch_id, authoring_id),
                )
                if (
                    _git(repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
                    != head_sha
                ):
                    raise AuthoringError(
                        "target branch moved before author transaction committed"
                    )
                completed = _author_transition_locked(
                    conn, repo_path=repo_path, branch_name=transition["branch_name"]
                )
                assert completed is not None
                _assert_completed_author_locked(conn, completed)
                completed["recovered_ref"] = recovered_ref
                conn.commit()
    with fix_branches.branch_ref_lock(repo_path):
        if (
            _git(repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
            != head_sha
        ):
            raise AuthoringError(
                "non-cooperating writer moved target branch after author commit"
            )
        try:
            anchored = _git(
                repo_path, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}"
            )
        except ValueError:
            anchored = None
        if anchored == head_sha:
            _git(repo_path, "update-ref", "-d", anchor_ref, head_sha)
        elif anchored is not None:
            raise AuthoringError("prepared author anchor moved after finalization")
    return _author_result(
        completed,
        attempt,
        recovered=(
            not prepared_here
            or bool(completed.get("recovered_ref"))
            or transition["terminal_kind"] is not None
        ),
    )


def author_branch(
    repo_path: str,
    *,
    base_ref: str,
    branch_name: str,
    backend: str,
    backend_config: dict,
    workorder_files: list[str] | None = None,
    workorder_ref: str | None = None,
    work_type: str | None = None,
    finding: int | None = None,
    allow_unresolved: bool = False,
    author_context: dict | None = None,
) -> dict:
    """Author or recover one exact, write-ahead branch transition.

    The full contract is durable before a backend runs. The candidate is
    created detached, pinned by a hidden ref, and recorded before its public
    branch ref appears. Publication, branch registration, authoring provenance
    and the terminal event then commit as one DB -> Git locked transition.
    """
    repo_path = str(Path(repo_path).resolve())
    _route_or_refuse(
        work_type,
        workorder_ref=workorder_ref,
        repo_path=repo_path,
        branch_name=branch_name,
    )
    impl = _make_backend(backend, backend_config)
    normalized_context = _validated_author_context(author_context)
    write_scope = _validated_workorder_files(workorder_files)
    _full_context_json, full_context_digest = _context_json_and_digest(
        normalized_context
    )
    _semantic_context_json, semantic_context_digest = _context_json_and_digest(
        _semantic_author_context(normalized_context)
    )
    provenance = {**impl.provenance(), "workorder_files": write_scope}
    transition = _prepare_author_transition(
        repo_path=repo_path,
        branch_name=branch_name,
        base_ref=base_ref,
        backend=backend,
        requested_workorder_ref=workorder_ref,
        finding=finding,
        allow_unresolved=allow_unresolved,
        work_type=work_type,
        workorder_files=write_scope,
        provenance=provenance,
        semantic_context_digest=semantic_context_digest,
        full_context_digest=full_context_digest,
    )
    created_here = bool(transition.pop("_created_here", False))
    with _author_transition_lock(transition["contract_digest"]):
        transition = get_author_transition(repo_path, branch_name)
        assert transition is not None
        if transition["terminal_kind"] == "refused":
            raise WorkOrderRefused(
                transition["terminal_detail"], int(transition["refusal_id"])
            )
        if transition["terminal_kind"] is not None:
            return _complete_author_transition(transition, prepared_here=False)
        attempt = _prepare_author_attempt(transition, normalized_context)
        recovered_candidate = _candidate_from_durable_state(transition, attempt)
        if recovered_candidate is None:
            worktree = _author_worktree_path(transition["contract_digest"])
            worktree.parent.mkdir(parents=True, exist_ok=True)
            _assert_repo_checkout_safe(repo_path)
            committed = False
            candidate_recorded = False
            attempt_failed = False
            anchored = False
            interrupted = False
            try:
                with fix_branches.branch_ref_lock(repo_path):
                    with suppress(ValueError):
                        _git(repo_path, "worktree", "prune", "--expire=now")
                    if not worktree.exists():
                        _git(
                            repo_path,
                            "worktree",
                            "add",
                            "--detach",
                            str(worktree),
                            transition["base_sha"],
                        )
                git_control = _capture_worktree_git(worktree, repo_path)
                try:
                    impl.apply(
                        worktree,
                        {
                            "workorder_ref": transition["stored_workorder_ref"],
                            "base_sha": transition["base_sha"],
                            "branch_name": branch_name,
                            "author_context": normalized_context,
                        },
                    )
                except WorkOrderRefused as exc:
                    if _worktree_git(git_control, "status", "--porcelain"):
                        raise AuthoringError("Author refusal cannot classify an edited worktree as refuted") from exc
                    refusal_id = _record_author_refusal(transition, attempt, str(exc))
                    raise WorkOrderRefused(str(exc), refusal_id) from None
                _worktree_git(git_control, "add", "-A")
                if not _worktree_git(git_control, "status", "--porcelain"):
                    raise AuthoringError(
                        f"backend {backend!r} produced an EMPTY diff for "
                        f"{branch_name!r} — refusing to create an empty commit"
                    )
                _enforce_write_scope(
                    git_control,
                    base_sha=transition["base_sha"],
                    backend=backend,
                    workorder_files=write_scope,
                )
                _worktree_git(
                    git_control,
                    "commit",
                    "-m",
                    _author_commit_message(transition, attempt),
                )
                head_sha = _worktree_git(git_control, "rev-parse", "HEAD")
                committed = True
                _verify_author_candidate(repo_path, transition, attempt, head_sha)
                _anchor_prepared_author_commit(repo_path, transition, head_sha)
                anchored = True
                transition = _record_author_candidate(transition, attempt, head_sha)
                candidate_recorded = True
            except AuthoringError as exc:
                if not anchored:
                    attempt_failed = True
                    _record_failed_author_attempt(attempt, exc)
                raise
            except (KeyboardInterrupt, SystemExit):
                interrupted = True
                raise
            finally:
                if not interrupted and (not committed or candidate_recorded or attempt_failed):
                    _cleanup_author_worktree(repo_path, worktree)
        else:
            transition = recovered_candidate
        return _complete_author_transition(
            transition,
            prepared_here=created_here and recovered_candidate is None,
        )


@contextmanager
def _repair_draft_worktree(repo_path, old_head_sha, contract_digest, repair_context):
    material = json.dumps([repo_path, old_head_sha, contract_digest, repair_context], sort_keys=True, separators=(',', ':'))
    identity = hashlib.sha256(material.encode()).hexdigest()
    parent = dbutil.data_home() / 'repair-worktrees'
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    worktree = parent / identity
    with _author_transition_lock(identity):
        if worktree.is_symlink():
            raise AuthoringError('Repair draft worktree cannot be a symlink')
        if worktree.exists():
            control = _capture_worktree_git(worktree, repo_path)
            if _worktree_git(control, 'rev-parse', 'HEAD') != old_head_sha:
                raise AuthoringError('Repair draft has an unexpected HEAD; preserving it for review')
        else:
            _assert_repo_checkout_safe(repo_path)
            _git(repo_path, 'worktree', 'add', '--detach', str(worktree), old_head_sha)
        completed = False
        try:
            yield worktree
            completed = True
        except WorkOrderRefused as exc:
            control = _capture_worktree_git(worktree, repo_path)
            if _worktree_git(control, 'status', '--porcelain'):
                raise AuthoringError('Repair refusal cannot discard an existing draft; preserving it') from exc
            raise
        except Exception as exc:
            exc.retained_repair_worktree = str(worktree)
            raise
        finally:
            if completed:
                _cleanup_author_worktree(repo_path, worktree)


def repair_branch(
    fix_branch_id: int,
    *,
    backend: str,
    backend_config: dict,
    workorder_files: list[str] | None,
    source_validation_id: int,
    author_context: dict | None = None,
) -> dict:
    """Repair the exact current failed head, preserving branch identity/base.

    Work happens on a detached checkout of the registered head.  The backend
    may only produce one new commit, the cumulative original-base-to-new-index
    diff must remain inside the original WorkOrder scope, and the named branch
    moves with ``git update-ref <ref> <new> <old>`` only while a SQLite write
    transaction proves that the latest validation of the old head still
    failed.  The ref CAS, registered-head advance, and immutable repair
    provenance are one serialized decision.  If the process dies after the
    ref CAS, SQLite rolls back and the trailer-bound commit is reconciled on
    the next call without running the backend again.
    """
    branch = fix_branches.get_branch(fix_branch_id)
    repo_path = branch["repo_path"]
    old_head_sha = branch["head_sha"]
    write_scope = _validated_workorder_files(workorder_files)
    original_scope = _original_workorder_scope(fix_branch_id)
    if write_scope != original_scope:
        raise AuthoringError(
            f"repair WorkOrder.files {write_scope!r} does not exactly match the "
            f"original immutable scope {original_scope!r}"
        )

    with dbutil.connect() as conn:
        validation_row = conn.execute(
            "SELECT * FROM fix_branch_validation WHERE id=?",
            (source_validation_id,),
        ).fetchone()
    if validation_row is None:
        raise LookupError(f"no fix_branch_validation with id {source_validation_id}")
    validation = dict(validation_row)
    if int(validation["fix_branch_id"]) != fix_branch_id:
        raise AuthoringError(
            f"validation {source_validation_id} belongs to fix_branch "
            f"{validation['fix_branch_id']}, not {fix_branch_id}"
        )
    if validation["passed"]:
        raise AuthoringError(
            f"validation {source_validation_id} passed; only a failed validation "
            "can source an automatic repair"
        )

    prepared = fix_branches.get_repair_transition(
        source_validation_id=source_validation_id
    )
    if prepared is not None:
        return _complete_prepared_repair(
            branch=branch,
            validation=validation,
            transition=prepared,
            prepared_here=False,
        )

    impl = _make_backend(backend, backend_config or {})
    repair_context = _validated_author_context(author_context)
    repair_context.update(
        {
            "WORKORDER_REPAIR_BRANCH_ID": str(fix_branch_id),
            "WORKORDER_REPAIR_VALIDATION_ID": str(source_validation_id),
            "WORKORDER_REPAIR_LOG_DIGEST": str(validation["log_digest"] or ""),
        }
    )
    repair_context = _validated_author_context(repair_context)
    attempt = repair_context.get("WORKORDER_REPAIR_ATTEMPT", "")
    expected_provenance = _repair_provenance(
        impl=impl,
        validation=validation,
        workorder_files=write_scope,
        attempt=attempt,
    )
    contract_digest = _repair_contract_digest(
        branch=branch,
        validation=validation,
        backend=backend,
        impl=impl,
        workorder_files=write_scope,
        attempt=attempt,
    )

    # Idempotent completion after provenance and/or the DB advance landed.
    existing = _repair_authoring(fix_branch_id, source_validation_id)
    if existing is not None:
        provenance = existing["provenance"]
        new_head_sha = existing["head_sha"]
        if (
            provenance != expected_provenance
            or existing["base_sha"] != branch["base_sha"]
        ):
            raise AuthoringError(
                f"source validation {source_validation_id} already has conflicting "
                "canonical backend/repair provenance"
            )
        ref_head = _git(
            repo_path,
            "rev-parse",
            "--verify",
            f"refs/heads/{branch['branch_name']}^{{commit}}",
        )
        if ref_head != new_head_sha:
            raise AuthoringError(
                f"registered branch ref moved to {ref_head[:12]} after repair "
                f"provenance recorded {new_head_sha[:12]}"
            )
        if branch["head_sha"] != new_head_sha:
            raise AuthoringError(
                f"legacy repair authoring {existing['id']} records head "
                f"{new_head_sha[:12]} but fix_branch {fix_branch_id} still names "
                f"{branch['head_sha'][:12]}; no prepared transition exists, so "
                "the registry cannot be advanced safely"
            )
        patch_digest = fix_branches._patch_digest(
            repo_path, branch["base_sha"], new_head_sha
        )
        if (
            patch_digest != branch["patch_digest"]
            or patch_digest != existing["patch_digest"]
        ):
            raise AuthoringError(
                f"legacy repair authoring {existing['id']} patch digest disagrees "
                "with Git or the branch registry"
            )
        return _repair_result(
            branch=branch,
            validation=validation,
            authoring_id=int(existing["id"]),
            head_sha=new_head_sha,
            patch_digest=patch_digest,
            backend=backend,
            workorder_files=write_scope,
            recovered=True,
        )

    current = next(
        (
            v for v in reversed(branch["validations"])
            if v["tested_sha"] == old_head_sha
            and v["green_cmd"] == validation["green_cmd"]
        ),
        None,
    )
    if branch["status"] != "failed":
        raise AuthoringError(
            f"fix_branch {fix_branch_id} is {branch['status']!r}; repair requires "
            "the current registered head to have failed validation"
        )
    # A validation may have been queued immediately before another worker
    # records the same deterministic failure for the same immutable head.  The
    # older row remains exact evidence in that case; rejecting it solely by row
    # id turns harmless duplicate validation into a permanently stale repair.
    # A newer pass for this check invalidates the source; other checks do not.
    if (
        validation["tested_sha"] != old_head_sha
        or current is None
        or current["tested_sha"] != old_head_sha
        or current["passed"]
    ):
        raise AuthoringError(
            f"validation {source_validation_id} is not the current exact failed "
            f"validation of fix_branch {fix_branch_id} head {old_head_sha[:12]}"
        )

    branch_ref = f"refs/heads/{branch['branch_name']}"
    ref_head = _git(repo_path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
    if ref_head != old_head_sha:
        raise AuthoringError(
            f"registered branch ref is {ref_head[:12]}, not exact failed head "
            f"{old_head_sha[:12]}; no immutable prepared repair contract "
            "authorizes recovery"
        )
    else:
        with _repair_draft_worktree(repo_path, old_head_sha, contract_digest, repair_context) as worktree:
            from bin.draft_checkpoint import restore_checked_draft
            restore_checked_draft(fix_branch_id, worktree)
            git_control = _capture_worktree_git(worktree, repo_path)
            impl.apply(
                worktree,
                {
                    "workorder_ref": branch["workorder_ref"],
                    "base_sha": old_head_sha,
                    "branch_name": branch["branch_name"],
                    "author_context": repair_context,
                },
            )
            if _worktree_git(git_control, "rev-parse", "HEAD") != old_head_sha:
                raise AuthoringError(
                    "repair backend created commits; it must leave one staged/working "
                    "diff so the bridge can create the single auditable repair commit"
                )
            _worktree_git(git_control, "add", "-A")
            if not _worktree_git(git_control, "status", "--porcelain"):
                raise AuthoringError(
                    f"backend {backend!r} produced an EMPTY repair diff for "
                    f"fix_branch {fix_branch_id}"
                )
            _enforce_write_scope(
                git_control,
                base_sha=branch["base_sha"],
                backend=backend,
                workorder_files=write_scope,
            )
            _worktree_git(
                git_control,
                "commit",
                "-m",
                _repair_commit_message(
                    fix_branch_id,
                    source_validation_id,
                    old_head_sha,
                    attempt,
                    contract_digest,
                ),
            )
            new_head_sha = _worktree_git(git_control, "rev-parse", "HEAD")
            parents = _worktree_git(
                git_control, "rev-list", "--parents", "-n", "1", new_head_sha
            ).split()
            if parents != [new_head_sha, old_head_sha]:
                raise RuntimeError(
                    "repair bridge did not create exactly one child commit"
                )

    patch_digest = fix_branches._patch_digest(
        repo_path, branch["base_sha"], new_head_sha
    )
    new_head_sha, _reused_anchor = _anchor_prepared_repair_commit(
        repo_path,
        new_head_sha,
        fix_branch_id=fix_branch_id,
        source_validation_id=source_validation_id,
        old_head_sha=old_head_sha,
        contract_digest=contract_digest,
    )
    patch_digest = fix_branches._patch_digest(
        repo_path, branch["base_sha"], new_head_sha
    )
    try:
        transition = fix_branches.prepare_failed_head_advance(
            fix_branch_id,
            source_validation_id=source_validation_id,
            expected_old_sha=old_head_sha,
            new_head_sha=new_head_sha,
            patch_digest=patch_digest,
            backend=backend,
            contract_digest=contract_digest,
            provenance=expected_provenance,
        )
    except ValueError as exc:
        raise AuthoringError(str(exc)) from exc
    return _complete_prepared_repair(
        branch=branch,
        validation=validation,
        transition=transition,
        prepared_here=not _reused_anchor,
    )


def author_candidates(
    repo_path: str,
    *,
    base_ref: str,
    candidates: list[dict],
    workorder_files: list[str] | None = None,
    workorder_ref: str | None = None,
    work_type: str | None = None,
    finding: int | None = None,
    allow_unresolved: bool = False,
    author_context: dict | None = None,
) -> list[dict]:
    """Author N ``{branch_name, backend, backend_config}`` candidates independently from
    the SAME base SHA (resolved once; asserted on every result). Work-type routing runs
    ONCE for the batch: one refusal row, not N.
    """
    if not candidates:
        raise AuthoringError("author_candidates requires at least one candidate")
    repo_path = str(Path(repo_path).resolve())
    _route_or_refuse(work_type, workorder_ref=workorder_ref, repo_path=repo_path)
    base_sha = _git(repo_path, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    results = [
        author_branch(
            repo_path,
            base_ref=base_sha,
            branch_name=cand["branch_name"],
            backend=cand["backend"],
            backend_config=cand.get("backend_config") or {},
            workorder_files=workorder_files,
            workorder_ref=workorder_ref,
            work_type=work_type,
            finding=finding,
            allow_unresolved=allow_unresolved,
            author_context=author_context,
        )
        for cand in candidates
    ]
    assert all(r["base_sha"] == base_sha for r in results), (
        "candidate authored from a different base — invariant violated"
    )
    return results


def get_authoring(fix_branch_id: int) -> list[dict]:
    """All branch_authoring rows for a fix_branch (provenance decoded)."""
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM branch_authoring WHERE fix_branch_id=? ORDER BY id",
            (fix_branch_id,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if d.get("provenance"):
            d["provenance"] = json.loads(d["provenance"])
        out.append(d)
    return out


def main(argv: list[str] | None = None) -> int:
    args = subcommands(
        __doc__.splitlines()[0],
        [
            (
                name,
                [
                    "--repo",
                    ("--config", {"required": True, "help": f"JSON file: {shape}"}),
                    (
                        "--allow-unresolved",
                        {"action": "store_true", "help": ALLOW_UNRESOLVED_HELP},
                    ),
                ],
                help_,
            )
            for name, help_, shape in (
                (
                    "author",
                    "author ONE branch from a JSON config",
                    "{base_ref, branch_name, backend, backend_config, files, workorder_ref?, work_type?, finding?}",
                ),
                (
                    "author-candidates",
                    "author N candidates from the SAME base (JSON config)",
                    (
                        "{base_ref, candidates: [{branch_name, backend, backend_config}, ...], "
                        "files, workorder_ref?, work_type?, finding?}"
                    ),
                ),
            )
        ],
        prog="branch_author.py",
    ).parse_args(argv)
    init()
    try:
        cfg = json.loads(Path(args.config).read_text())
        common = {
            "workorder_files": cfg.get("files"),
            "workorder_ref": cfg.get("workorder_ref"),
            "work_type": cfg.get("work_type"),
            "finding": cfg.get("finding"),
            "allow_unresolved": args.allow_unresolved,
            "author_context": cfg.get("author_context"),
        }
        if args.cmd == "author":
            dbutil.print_json(
                author_branch(
                    args.repo,
                    base_ref=cfg["base_ref"],
                    branch_name=cfg["branch_name"],
                    backend=cfg["backend"],
                    backend_config=cfg.get("backend_config") or {},
                    **common,
                )
            )
        else:
            dbutil.print_json(
                author_candidates(
                    args.repo,
                    base_ref=cfg["base_ref"],
                    candidates=cfg["candidates"],
                    **common,
                )
            )
    except NotAuthorable as exc:
        print(f"routed-to-human: {exc}", file=sys.stderr)
        return 3
    except (AuthoringError, ValueError, LookupError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


_AUTHOR_ATTEMPT_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS branch_author_attempt (
      id                      INTEGER PRIMARY KEY AUTOINCREMENT,
      transition_id           INTEGER NOT NULL REFERENCES branch_author_transition(id),
      ordinal                 INTEGER NOT NULL CHECK (ordinal >= 1),
      dispatch_id             INTEGER CHECK (dispatch_id IS NULL OR dispatch_id >= 1),
      author_context          TEXT NOT NULL CHECK (json_valid(author_context)),
      author_context_digest   TEXT NOT NULL CHECK (
                                length(author_context_digest)=64 AND
                                author_context_digest=lower(author_context_digest) AND
                                author_context_digest NOT GLOB '*[^0123456789abcdef]*'),
      semantic_context_digest TEXT NOT NULL CHECK (
                                length(semantic_context_digest)=64 AND
                                semantic_context_digest=lower(semantic_context_digest) AND
                                semantic_context_digest NOT GLOB '*[^0123456789abcdef]*'),
      backend_contract_digest TEXT NOT NULL CHECK (
                                length(backend_contract_digest)=64 AND
                                backend_contract_digest=lower(backend_contract_digest) AND
                                backend_contract_digest NOT GLOB '*[^0123456789abcdef]*'),
      legacy                  INTEGER NOT NULL DEFAULT 0 CHECK (legacy IN (0,1)),
      created_at              TEXT NOT NULL DEFAULT (datetime('now')),
      UNIQUE(transition_id, ordinal),
      UNIQUE(transition_id, dispatch_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS branch_author_attempt_event (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      attempt_id      INTEGER NOT NULL UNIQUE REFERENCES branch_author_attempt(id),
      kind            TEXT NOT NULL CHECK (kind IN ('failed','refused','candidate')),
      candidate_id    INTEGER UNIQUE REFERENCES branch_author_transition_candidate(id),
      refusal_id      INTEGER UNIQUE REFERENCES work_type_refusal(id),
      detail          TEXT NOT NULL DEFAULT '' CHECK (length(detail) <= 480),
      evidence_digest TEXT NOT NULL CHECK (
                        length(evidence_digest)=64 AND
                        evidence_digest=lower(evidence_digest) AND
                        evidence_digest NOT GLOB '*[^0123456789abcdef]*'),
      created_at      TEXT NOT NULL DEFAULT (datetime('now')),
      CHECK (
        (kind='failed' AND candidate_id IS NULL AND refusal_id IS NULL AND
         length(detail) BETWEEN 1 AND 480) OR
        (kind='refused' AND candidate_id IS NULL AND refusal_id IS NOT NULL AND
         length(detail) BETWEEN 1 AND 480) OR
        (kind='candidate' AND candidate_id IS NOT NULL AND refusal_id IS NULL AND
         detail='')
      )
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_branch_author_candidate_attempt
      ON branch_author_transition_candidate(attempt_id) WHERE attempt_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_branch_authoring_attempt
      ON branch_authoring(author_attempt_id) WHERE author_attempt_id IS NOT NULL
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_immutable
      BEFORE UPDATE ON branch_author_attempt
      BEGIN SELECT RAISE(ABORT, 'branch_author_attempt rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_no_delete
      BEFORE DELETE ON branch_author_attempt
      BEGIN SELECT RAISE(ABORT, 'branch_author_attempt rows are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_event_immutable
      BEFORE UPDATE ON branch_author_attempt_event
      BEGIN SELECT RAISE(ABORT, 'branch_author_attempt_event rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_event_no_delete
      BEFORE DELETE ON branch_author_attempt_event
      BEGIN SELECT RAISE(ABORT, 'branch_author_attempt_event rows are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_candidate_attempt_required
      BEFORE INSERT ON branch_author_transition_candidate
      WHEN NEW.attempt_id IS NULL
      BEGIN SELECT RAISE(ABORT, 'author candidate requires its producing attempt'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_candidate_attempt_matches
      BEFORE INSERT ON branch_author_transition_candidate
      WHEN NOT EXISTS (
        SELECT 1 FROM branch_author_attempt a
        WHERE a.id=NEW.attempt_id AND a.transition_id=NEW.transition_id)
      BEGIN SELECT RAISE(ABORT, 'author candidate attempt does not match transition'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_candidate_event_matches
      BEFORE INSERT ON branch_author_attempt_event
      WHEN NEW.kind='candidate' AND NOT EXISTS (
        SELECT 1 FROM branch_author_transition_candidate c
        JOIN branch_author_attempt a ON a.id=NEW.attempt_id
        WHERE c.id=NEW.candidate_id AND c.attempt_id=NEW.attempt_id
          AND c.transition_id=a.transition_id)
      BEGIN SELECT RAISE(ABORT, 'candidate event does not match its attempt'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_attempt_refusal_event_matches
      BEFORE INSERT ON branch_author_attempt_event
      WHEN NEW.kind='refused' AND NOT EXISTS (
        SELECT 1 FROM work_type_refusal r
        JOIN branch_author_attempt a ON a.id=NEW.attempt_id
        JOIN branch_author_transition t ON t.id=a.transition_id
        WHERE r.id=NEW.refusal_id
          AND r.repo_path=t.repo_path
          AND r.branch_name=t.branch_name
          AND r.work_type=CASE WHEN t.work_type='' THEN 'undeclared'
                               ELSE t.work_type END
          AND r.workorder_ref IS t.stored_workorder_ref)
      BEGIN SELECT RAISE(ABORT,
        'refusal event does not match its author transition'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS branch_author_transition_v2_only
      BEFORE INSERT ON branch_author_transition
      WHEN NEW.contract_version <> 2
      BEGIN SELECT RAISE(ABORT, 'new author transitions require contract version 2'); END
    """,
)
ATTEMPT_LOCAL_AUTHOR_CONTEXT_KEYS = frozenset({"WORKORDER_DISPATCH_ID"})
MAX_AUTHOR_ATTEMPT_DETAIL_BYTES = 480


def _context_json_and_digest(context: dict) -> tuple[str, str]:
    encoded = json.dumps(context, sort_keys=True, separators=(",", ":"))
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _semantic_author_context(context: dict) -> dict:
    """Work identity, excluding only explicitly modeled execution identity."""
    return {
        key: value
        for key, value in context.items()
        if key not in ATTEMPT_LOCAL_AUTHOR_CONTEXT_KEYS
    }


def _author_dispatch_id(context: dict) -> int | None:
    value = context.get("WORKORDER_DISPATCH_ID")
    if value is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise AuthoringError("WORKORDER_DISPATCH_ID must be a positive integer")
    return int(value)


def _bounded_attempt_detail(exc: BaseException) -> tuple[str, str]:
    full = f"{type(exc).__name__}: {exc}".strip()
    evidence_digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    raw = full.encode("utf-8")
    if len(raw) > MAX_AUTHOR_ATTEMPT_DETAIL_BYTES:
        raw = raw[: MAX_AUTHOR_ATTEMPT_DETAIL_BYTES - 3]
        while True:
            try:
                full = raw.decode("utf-8") + "..."
                break
            except UnicodeDecodeError:
                raw = raw[:-1]
    return full, evidence_digest


def _author_attempt_locked(
    conn, transition_id: int, *, attempt_id: int | None = None
) -> dict | None:
    where = (
        "a.id=?"
        if attempt_id is not None
        else "a.transition_id=? ORDER BY a.ordinal DESC LIMIT 1"
    )
    value = attempt_id if attempt_id is not None else transition_id
    row = conn.execute(
        "SELECT a.*,e.kind AS terminal_kind,e.candidate_id,e.refusal_id,"
        "e.detail AS terminal_detail,e.evidence_digest,t.repo_path,t.branch_name,"
        "t.contract_digest,t.author_context_digest AS transition_context_digest,"
        "t.contract_version "
        "FROM branch_author_attempt a "
        "JOIN branch_author_transition t ON t.id=a.transition_id "
        "LEFT JOIN branch_author_attempt_event e ON e.attempt_id=a.id "
        f"WHERE {where}",
        (value,),
    ).fetchone()
    if row is None:
        return None
    attempt = dict(row)
    try:
        context = json.loads(attempt["author_context"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise AuthoringError(
            f"author attempt {attempt['id']} has invalid context JSON"
        ) from exc
    if not isinstance(context, dict):
        raise AuthoringError(f"author attempt {attempt['id']} context is not an object")
    attempt["author_context"] = context
    if not attempt["legacy"]:
        _encoded, full_digest = _context_json_and_digest(context)
        _semantic, semantic_digest = _context_json_and_digest(
            _semantic_author_context(context)
        )
        transition_digest = (
            full_digest if int(attempt["contract_version"]) == 1 else semantic_digest
        )
        if (
            full_digest != attempt["author_context_digest"]
            or semantic_digest != attempt["semantic_context_digest"]
            or transition_digest != attempt["transition_context_digest"]
            or attempt["backend_contract_digest"] != attempt["contract_digest"]
            or _author_dispatch_id(context) != attempt["dispatch_id"]
        ):
            raise AuthoringError(f"author attempt {attempt['id']} contract is invalid")
    return attempt


def get_author_attempt(attempt_id: int) -> dict:
    """Return one append-only author attempt after revalidating its contract."""
    with dbutil.connect() as conn:
        _ensure_author_transition_schema(conn)
        row = conn.execute(
            "SELECT transition_id FROM branch_author_attempt WHERE id=?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise AuthoringError(f"author attempt {attempt_id} does not exist")
        attempt = _author_attempt_locked(
            conn, int(row["transition_id"]), attempt_id=attempt_id
        )
        assert attempt is not None
        return attempt


def author_attempts(transition_id: int) -> list[dict]:
    """Return append-only execution attempts for one semantic author transition."""
    with dbutil.connect() as conn:
        _ensure_author_transition_schema(conn)
        rows = conn.execute(
            "SELECT id FROM branch_author_attempt WHERE transition_id=? ORDER BY ordinal",
            (transition_id,),
        ).fetchall()
        return [
            _author_attempt_locked(conn, transition_id, attempt_id=int(row["id"]))
            for row in rows
        ]


def _same_author_attempt(attempt: dict, *, context: dict, digest: str) -> bool:
    return (
        attempt["author_context"] == context
        and attempt["author_context_digest"] == digest
        and attempt["dispatch_id"] == _author_dispatch_id(context)
    )


def _prepare_author_attempt(transition: dict, context: dict) -> dict:
    """Create or re-adopt one exact execution intent under the transition lock."""
    context_json, full_digest = _context_json_and_digest(context)
    _semantic_json, semantic_digest = _context_json_and_digest(
        _semantic_author_context(context)
    )
    dispatch_id = _author_dispatch_id(context)
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        fresh = _author_transition_locked(
            conn,
            repo_path=transition["repo_path"],
            branch_name=transition["branch_name"],
        )
        if fresh is None or fresh["contract_digest"] != transition["contract_digest"]:
            raise AuthoringError("semantic author transition disappeared or changed")
        if fresh["terminal_kind"] is not None:
            raise AuthoringError(
                f"author transition {fresh['id']} already terminated as "
                f"{fresh['terminal_kind']}"
            )
        if int(fresh["contract_version"]) == 1:
            if full_digest != fresh["author_context_digest"]:
                raise AuthoringError("legacy author transition context changed")
        elif semantic_digest != fresh["author_context_digest"]:
            raise AuthoringError("author attempt does not match semantic work identity")
        if fresh["candidate_attempt_id"] is not None:
            attempt = _author_attempt_locked(
                conn, int(fresh["id"]), attempt_id=int(fresh["candidate_attempt_id"])
            )
            if attempt is None or attempt["terminal_kind"] != "candidate":
                raise AuthoringError(
                    "prepared candidate has no exact producing attempt"
                )
            conn.commit()
            return attempt
        latest = _author_attempt_locked(conn, int(fresh["id"]))
        if latest is not None and latest["terminal_kind"] is None:
            if not _same_author_attempt(latest, context=context, digest=full_digest):
                raise AuthoringError(
                    f"author attempt {latest['id']} is still open for another "
                    "dispatch/context; refusing duplicate backend execution"
                )
            conn.commit()
            return latest
        if latest is not None and latest["terminal_kind"] != "failed":
            raise AuthoringError(
                f"author attempt {latest['id']} terminated as "
                f"{latest['terminal_kind']} without a transition outcome"
            )
        if (
            latest is not None
            and dispatch_id is not None
            and latest["dispatch_id"] == dispatch_id
        ):
            raise AuthoringError(
                f"author attempt {latest['id']} already failed for dispatch "
                f"{dispatch_id}: {latest['terminal_detail']}"
            )
        ordinal = 1 if latest is None else int(latest["ordinal"]) + 1
        cur = conn.execute(
            "INSERT INTO branch_author_attempt(transition_id,ordinal,dispatch_id,"
            "author_context,author_context_digest,semantic_context_digest,"
            "backend_contract_digest,legacy) VALUES (?,?,?,?,?,?,?,0)",
            (
                fresh["id"],
                ordinal,
                dispatch_id,
                context_json,
                full_digest,
                semantic_digest,
                fresh["contract_digest"],
            ),
        )
        attempt = _author_attempt_locked(
            conn, int(fresh["id"]), attempt_id=int(cur.lastrowid)
        )
        assert attempt is not None
        conn.commit()
        return attempt


def _record_failed_author_attempt(attempt: dict, exc: AuthoringError) -> dict:
    detail, evidence_digest = _bounded_attempt_detail(exc)
    with dbutil.connect(immediate=True) as conn:
        _ensure_author_transition_schema(conn)
        fresh = _author_attempt_locked(
            conn, int(attempt["transition_id"]), attempt_id=int(attempt["id"])
        )
        if fresh is None:
            raise AuthoringError("author attempt disappeared before failure record")
        if fresh["terminal_kind"] is not None:
            if (
                fresh["terminal_kind"] == "failed"
                and fresh["evidence_digest"] == evidence_digest
                and fresh["terminal_detail"] == detail
            ):
                conn.commit()
                return fresh
            raise AuthoringError(
                f"author attempt {fresh['id']} already terminated as "
                f"{fresh['terminal_kind']}"
            )
        transition = _author_transition_locked(
            conn, repo_path=attempt["repo_path"], branch_name=attempt["branch_name"]
        )
        if transition is not None and transition["candidate_head_sha"] is not None:
            raise AuthoringError("cannot fail an attempt after candidate publication")
        conn.execute(
            "INSERT INTO branch_author_attempt_event(attempt_id,kind,candidate_id,"
            "refusal_id,detail,evidence_digest) VALUES (?,'failed',NULL,NULL,?,?)",
            (fresh["id"], detail, evidence_digest),
        )
        result = _author_attempt_locked(
            conn, int(attempt["transition_id"]), attempt_id=int(attempt["id"])
        )
        assert result is not None
        conn.commit()
        return result


if __name__ == "__main__":
    sys.exit(main())
