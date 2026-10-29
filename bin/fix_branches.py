#!/usr/bin/env python3
"""Branch-fix spine: every validation/review row binds to ONE exact head SHA.

register_branch resolves base (merge-base with the default branch, or explicit) and
head, computes patch_digest = sha256 of ``git diff base..head``, and REJECTS merge
commits in base..head. refresh_head marks a moved tip 'stale' (unless shipped/rejected).
record_validation refuses a tested_sha that no longer matches the head;
current_validation returns only head-matching rows. record_review approve REQUIRES a
current passed validation and goes through bin.approvals.authorize (ApprovalDenied
propagates) + an approval_event audit row.

Schema (bin/judgement_schema.sql via ``init()``): fix_branch mutable;
fix_branch_validation / fix_branch_review append-only (triggers RAISE(ABORT)).

CLI (debug aid): register, list, get, refresh, review. Host validation is retired.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, gitutil
from bin.cliutil import subcommands
from bin.operator_identity import authoritative_actor as _authoritative_actor
from bin.operator_identity import identity_source as _identity_source

STATUSES = (
    "registered",
    "validating",
    "validated",
    "failed",
    "stale",
    "approved",
    "rejected",
    "shipping",
    "shipped",
    "rolled-back",
)
TERMINAL_STATUSES = ("shipped", "rejected")
_STATUS_LOCKED = TERMINAL_STATUSES + ("shipping",)
DECISIONS = ("approve", "reject", "needs-changes")

ALLOW_UNRESOLVED_HELP = (
    "accept a workorder_ref that does not resolve in this DB; "
    "it is stamped 'unresolved-ref:<ref>' (exploratory use)"
)


class _TransactionConnection:
    """Restricted connection view for callbacks inside an owned transaction."""

    __slots__ = ("__conn",)

    def __init__(self, conn: sqlite3.Connection):
        self.__conn = conn

    @property
    def in_transaction(self) -> bool:
        return self.__conn.in_transaction

    @staticmethod
    def _guard(statement) -> None:
        sql = str(statement)
        while True:
            stripped = sql.lstrip()
            if stripped.startswith("--") and "\n" in stripped:
                sql = stripped.split("\n", 1)[1]
                continue
            if stripped.startswith("/*") and "*/" in stripped:
                sql = stripped.split("*/", 1)[1]
                continue
            break
        if re.match(
            r"(?i)^(commit|end|rollback|vacuum|attach|detach|pragma)\b", stripped
        ):
            raise RuntimeError("transaction callback cannot control its transaction")

    def execute(self, statement, *args, **kwargs):
        self._guard(statement)
        return self.__conn.execute(statement, *args, **kwargs)

    def executemany(self, statement, *args, **kwargs):
        self._guard(statement)
        return self.__conn.executemany(statement, *args, **kwargs)


def _invoke_transaction_callback(conn, callback, *args) -> None:
    """Run a projector without exposing commit/rollback/executescript."""
    if not conn.in_transaction:
        raise RuntimeError("transaction callback requires an active transaction")
    callback(_TransactionConnection(conn), *args)
    if not conn.in_transaction:
        raise RuntimeError("transaction callback ended its caller's transaction")


def init() -> None:
    """Apply the shared schema file. Idempotent."""
    from bin import catalog

    catalog.init()
    with dbutil.connect() as conn:
        _ensure_validation_schema(conn)
        _ensure_repair_transition_schema(conn)
        conn.commit()


_VALIDATION_MIGRATIONS = (
    ("environment_digest", "TEXT"),
    ("environment_json", "TEXT"),
)

_REPAIR_TRANSITION_SCHEMA_COMPONENT = "fix-branch-repair-transition"
_REPAIR_TRANSITION_SCHEMA_VERSION = 1
_REPAIR_TRANSITION_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS fix_branch_repair_transition (
      id                   INTEGER PRIMARY KEY AUTOINCREMENT,
      fix_branch_id        INTEGER NOT NULL REFERENCES fix_branch(id),
      source_validation_id INTEGER NOT NULL UNIQUE
                           REFERENCES fix_branch_validation(id),
      base_sha             TEXT NOT NULL CHECK (
                             length(base_sha) = 40 AND
                             base_sha = lower(base_sha) AND
                             base_sha NOT GLOB '*[^0123456789abcdef]*'),
      old_head_sha         TEXT NOT NULL CHECK (
                             length(old_head_sha) = 40 AND
                             old_head_sha = lower(old_head_sha) AND
                             old_head_sha NOT GLOB '*[^0123456789abcdef]*'),
      new_head_sha         TEXT NOT NULL CHECK (
                             length(new_head_sha) = 40 AND
                             new_head_sha = lower(new_head_sha) AND
                             new_head_sha NOT GLOB '*[^0123456789abcdef]*'),
      patch_digest         TEXT NOT NULL CHECK (
                             length(patch_digest) = 64 AND
                             patch_digest = lower(patch_digest) AND
                             patch_digest NOT GLOB '*[^0123456789abcdef]*'),
      backend              TEXT NOT NULL CHECK (backend IN ('fixture','command')),
      contract_digest      TEXT NOT NULL CHECK (
                             length(contract_digest) = 64 AND
                             contract_digest = lower(contract_digest) AND
                             contract_digest NOT GLOB '*[^0123456789abcdef]*'),
      provenance           TEXT NOT NULL CHECK (json_valid(provenance)),
      created_at           TEXT NOT NULL DEFAULT (datetime('now')),
      UNIQUE(fix_branch_id, new_head_sha)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fix_branch_repair_transition_branch
      ON fix_branch_repair_transition(fix_branch_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS fix_branch_repair_transition_event (
      id            INTEGER PRIMARY KEY AUTOINCREMENT,
      transition_id INTEGER NOT NULL UNIQUE
                    REFERENCES fix_branch_repair_transition(id),
      kind          TEXT NOT NULL CHECK (kind IN ('finalized','aborted')),
      authoring_id  INTEGER REFERENCES branch_authoring(id),
      detail        TEXT NOT NULL DEFAULT '',
      created_at    TEXT NOT NULL DEFAULT (datetime('now')),
      CHECK (
        (kind = 'finalized' AND authoring_id IS NOT NULL) OR
        (kind = 'aborted' AND authoring_id IS NULL)
      )
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_repair_transition_immutable
      BEFORE UPDATE ON fix_branch_repair_transition
      BEGIN SELECT RAISE(ABORT,
        'fix_branch_repair_transition rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_repair_transition_no_delete
      BEFORE DELETE ON fix_branch_repair_transition
      BEGIN SELECT RAISE(ABORT,
        'fix_branch_repair_transition rows are append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_repair_transition_event_immutable
      BEFORE UPDATE ON fix_branch_repair_transition_event
      BEGIN SELECT RAISE(ABORT,
        'fix_branch_repair_transition_event rows are immutable'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS fix_branch_repair_transition_event_no_delete
      BEFORE DELETE ON fix_branch_repair_transition_event
      BEGIN SELECT RAISE(ABORT,
        'fix_branch_repair_transition_event rows are append-only'); END
    """,
)


def _repair_transition_schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT version FROM fix_branch_schema_version WHERE component=?",
            (_REPAIR_TRANSITION_SCHEMA_COMPONENT,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row["version"]) if row is not None else 0


def _ensure_repair_transition_schema(conn: sqlite3.Connection) -> None:
    """Apply the append-only repair-ledger migration once, transactionally.

    The common path performs one read of the version table and no DDL. A
    missing/outdated schema is serialized by ``BEGIN IMMEDIATE`` with a second
    version check, so concurrent initializers cannot race or expose a partial
    ledger. Statements use ``execute`` rather than ``executescript`` because
    callers may already own the surrounding write transaction.
    """
    version = _repair_transition_schema_version(conn)
    if version == _REPAIR_TRANSITION_SCHEMA_VERSION:
        return
    if version > _REPAIR_TRANSITION_SCHEMA_VERSION:
        raise RuntimeError(
            "fix-branch repair schema is newer than this program: "
            f"{version} > {_REPAIR_TRANSITION_SCHEMA_VERSION}"
        )

    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        version = _repair_transition_schema_version(conn)
        if version == _REPAIR_TRANSITION_SCHEMA_VERSION:
            if owns_transaction:
                conn.commit()
            return
        if version > _REPAIR_TRANSITION_SCHEMA_VERSION:
            raise RuntimeError(
                "fix-branch repair schema is newer than this program: "
                f"{version} > {_REPAIR_TRANSITION_SCHEMA_VERSION}"
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fix_branch_schema_version ("
            "component TEXT PRIMARY KEY,version INTEGER NOT NULL CHECK(version >= 1),"
            "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
        )
        for statement in _REPAIR_TRANSITION_SCHEMA:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO fix_branch_schema_version(component,version,applied_at) "
            "VALUES (?,?,datetime('now')) "
            "ON CONFLICT(component) DO UPDATE SET version=excluded.version,"
            "applied_at=excluded.applied_at",
            (
                _REPAIR_TRANSITION_SCHEMA_COMPONENT,
                _REPAIR_TRANSITION_SCHEMA_VERSION,
            ),
        )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def _transition_dict(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["provenance"] = json.loads(result["provenance"])
    return result


def _validation_columns(conn: sqlite3.Connection) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(fix_branch_validation)")}


def _ensure_validation_schema(conn: sqlite3.Connection) -> None:
    """Add environment provenance to databases created before fingerprints.

    Historical rows intentionally remain NULL: inventing a digest for a run
    whose Nix runtime was never recorded would make an unsafe retry look
    reusable. New databases get the constrained columns and lookup index from
    judgement_schema.sql; the ALTER path is deliberately nullable for legacy
    rows and is idempotent.
    """
    columns = _validation_columns(conn)
    review_columns = {row[1] for row in conn.execute("PRAGMA table_info(fix_branch_review)")}
    missing = [item for item in _VALIDATION_MIGRATIONS if item[0] not in columns]
    missing_review_identity = "identity_source" not in review_columns
    owns_transaction = False
    if (missing or missing_review_identity) and not conn.in_transaction:
        # UI and worker startup run migrations concurrently. Serialize the
        # schema decision, then re-read it: the process that waited must not
        # replay ALTER statements chosen from a stale PRAGMA snapshot.
        conn.execute("BEGIN IMMEDIATE")
        owns_transaction = True
        columns = _validation_columns(conn)
        review_columns = {row[1] for row in conn.execute("PRAGMA table_info(fix_branch_review)")}

    try:
        for column, declaration in _VALIDATION_MIGRATIONS:
            if column not in columns:
                conn.execute(
                    f"ALTER TABLE fix_branch_validation ADD COLUMN {column} "
                    f"{declaration}"
                )
        if "identity_source" not in review_columns:
            conn.execute(
                "ALTER TABLE fix_branch_review ADD COLUMN identity_source TEXT NOT NULL "
                "DEFAULT 'legacy:unrecorded' CHECK (length(trim(identity_source)) "
                "BETWEEN 1 AND 256)"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fix_branch_validation_environment "
            "ON fix_branch_validation(fix_branch_id, tested_sha, green_cmd, "
            "environment_digest)"
        )
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def _default_branch(repo_path: str) -> str:
    """origin/HEAD, else init.defaultBranch / common-name probing, else the current HEAD's branch."""
    try:
        return gitutil.git(
            repo_path, "symbolic-ref", "refs/remotes/origin/HEAD"
        ).rsplit("/", 1)[-1]
    except ValueError:
        pass
    for name in ("main", "master"):
        try:
            gitutil.git(
                repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"
            )
            return name
        except ValueError:
            continue
    return gitutil.git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")


@contextmanager
def branch_ref_lock(repo_path: str):
    """Serialize application ref writers for one Git common directory.

    The lock lives under the service-owned data home, not in a candidate
    checkout, and its identity is the resolved common Git directory so the
    main checkout and every linked worktree share it.  Direct external Git
    writers cannot be forced to honor this advisory lock; callers still use
    Git CAS and verify the ref immediately before committing cross-store DB
    state.
    """
    raw_common = gitutil.git(repo_path, "rev-parse", "--git-common-dir")
    common = Path(raw_common)
    if not common.is_absolute():
        common = Path(repo_path) / common
    identity = hashlib.sha256(str(common.resolve()).encode("utf-8")).hexdigest()
    lock_dir = dbutil.data_home() / "git-ref-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{identity}.lock"
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def repair_anchor_ref(contract_digest: str) -> str:
    """The immutable hidden Git ref that keeps a prepared commit reachable."""
    if not re.fullmatch(r"[0-9a-f]{64}", contract_digest):
        raise ValueError("contract_digest must be 64 lowercase hex characters")
    return f"refs/data-tournaments/repair-prepared/{contract_digest}"


def _resolve_sha(repo_path: str, ref: str) -> str:
    return gitutil.git(repo_path, "rev-parse", "--verify", f"{ref}^{{commit}}")


def _require_exact_sha(repo_path: str, new_head_sha: str) -> None:
    if _resolve_sha(repo_path, new_head_sha) != new_head_sha:
        raise ValueError(
            f"new_head_sha must be an exact commit SHA, got {new_head_sha!r}"
        )


def _require_single_child(repo_path: str, new_head_sha: str, expected_old_sha: str) -> None:
    parents = gitutil.git(
        repo_path, "rev-list", "--parents", "-n", "1", new_head_sha
    ).split()
    if parents != [new_head_sha, expected_old_sha]:
        raise ValueError(
            f"new head {new_head_sha[:12]} is not exactly one child commit "
            f"of expected old head {expected_old_sha[:12]}"
        )


def _assert_no_merges(repo_path: str, base_sha: str, head_sha: str) -> None:
    merges = gitutil.git(repo_path, "rev-list", "--merges", f"{base_sha}..{head_sha}")
    if merges:
        raise ValueError(
            f"merge commits in {base_sha[:12]}..{head_sha[:12]} — branch fixes "
            f"must be linear (rebase, don't merge): {merges.splitlines()}"
        )


def _diffs_dir() -> Path:
    return dbutil.data_home() / "branch-diffs"


def _patch_digest(repo_path: str, base_sha: str, head_sha: str) -> str:
    """sha256 of ``git diff base..head``; also stores the diff at $DATA_TOURNAMENTS_HOME/branch-diffs/<digest>.patch so the UI can render it without the repo."""
    diffs = _diffs_dir()
    diffs.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=diffs, prefix=".patch-", delete=False
        ) as out:
            temporary = Path(out.name)
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "diff", f"{base_sha}..{head_sha}"],
                stdout=out,
                stderr=subprocess.PIPE,
                env=gitutil.git_env(),
                check=False,
            )
            # The UI reads immutable evidence through the shared state group.
            # NamedTemporaryFile defaults to owner-only, regardless of umask.
            os.fchmod(out.fileno(), 0o640)
            out.flush()
            os.fsync(out.fileno())
            size = out.tell()
        if proc.returncode != 0:
            raise ValueError(
                f"git diff failed in {repo_path}: "
                + proc.stderr[-16_384:].decode(errors="replace")
            )
        if size > MAX_PATCH_BYTES:
            raise ValueError(
                f"branch patch exceeds {MAX_PATCH_BYTES} byte evidence limit"
            )
        digest_state = hashlib.sha256()
        with temporary.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest_state.update(chunk)
        digest = digest_state.hexdigest()
        destination = diffs / f"{digest}.patch"
        if destination.exists() or destination.is_symlink():
            info = destination.lstat()
            if (
                destination.is_symlink()
                or not destination.is_file()
                or info.st_size != size
            ):
                raise ValueError("branch diff CAS path is unsafe or conflicting")
            flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(destination, flags)
            try:
                existing_digest = hashlib.sha256()
                remaining = info.st_size
                while remaining:
                    chunk = os.read(descriptor, min(1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("branch diff CAS path changed while read")
                    existing_digest.update(chunk)
                    remaining -= len(chunk)
                if os.read(descriptor, 1) or existing_digest.hexdigest() != digest:
                    raise ValueError("branch diff CAS path is unsafe or conflicting")
                if os.fstat(descriptor).st_uid == os.geteuid():
                    os.fchmod(descriptor, 0o640)
            finally:
                os.close(descriptor)
        else:
            os.link(temporary, destination, follow_symlinks=False)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return digest


def _changed_files(repo_path: str, base_sha: str, head_sha: str) -> list[dict]:
    """``git diff --name-status base..head`` as [{'status', 'path'}]; an unreadable repo yields []."""
    try:
        out = gitutil.git(repo_path, "diff", "--name-status", f"{base_sha}..{head_sha}")
    except ValueError:
        return []
    parts = [line.split("\t") for line in out.splitlines()]
    return [{"status": p[0], "path": p[-1]} for p in parts if p and p[0]]


UNRESOLVED_REF_STAMP = "unresolved-ref"
MAX_PATCH_BYTES = 32 * 1024 * 1024


def _workorder_ref_resolves(conn: sqlite3.Connection, ref: str) -> bool:
    """True when ``ref`` is an int-like pending_judgement id, a finding slug, a domain name, or an item claimed in work_dispatch (the claim is written before authoring, so a dispatched branch can name its item)."""
    ref = str(ref).strip()
    if not ref:
        return False
    try:
        probes = [("pending_judgement", "id", int(ref))]
    except ValueError:
        probes = []
    probes += [("finding", "slug", ref), ("domain", "name", ref)]
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_dispatch'"
    ).fetchone():
        probes.append(("work_dispatch", "item_id", ref))
    return any(
        conn.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (value,)).fetchone()
        for table, column, value in probes
    )


def _resolve_lineage(
    conn: sqlite3.Connection,
    *,
    workorder_ref: str | None,
    finding: int | None,
    allow_unresolved: bool,
) -> str | None:
    """Fail-closed: ``finding`` must exist (always); ``workorder_ref`` must resolve in the SAME DB else ValueError; ``allow_unresolved=True`` stamps '<UNRESOLVED_REF_STAMP>:<ref>'. Returns the value to STORE."""
    if (
        finding is not None
        and not conn.execute("SELECT 1 FROM finding WHERE id=?", (finding,)).fetchone()
    ):
        raise ValueError(f"finding {finding} does not exist in the finding table")
    if workorder_ref is None:
        return None
    if _workorder_ref_resolves(conn, workorder_ref):
        return workorder_ref
    if allow_unresolved:
        return f"{UNRESOLVED_REF_STAMP}:{workorder_ref}"
    raise ValueError(
        f"workorder_ref does not resolve: {workorder_ref!r} is not a "
        "pending_judgement id, finding slug, domain name, or dispatched "
        "item id in this DB (pass allow_unresolved=True / "
        "--allow-unresolved for exploratory use — the ref will be stamped "
        "'unresolved-ref')"
    )


def _insert_branch_locked(
    conn,
    *,
    repo_path: str,
    branch_name: str,
    base_sha: str,
    head_sha: str,
    finding: int | None,
    stored_ref: str | None,
) -> int:
    """Insert an exact branch while caller owns DB + repository-ref locks."""
    if not conn.in_transaction:
        raise RuntimeError("branch registration requires an active transaction")
    branch_ref = f"refs/heads/{branch_name}"
    if _resolve_sha(repo_path, branch_ref) != head_sha:
        raise ValueError(
            f"branch {branch_name!r} does not name expected head {head_sha[:12]}"
        )
    if gitutil.git(repo_path, "merge-base", base_sha, head_sha) != base_sha:
        raise ValueError("prepared branch head does not descend from its exact base")
    _assert_no_merges(repo_path, base_sha, head_sha)
    digest = _patch_digest(repo_path, base_sha, head_sha)
    try:
        cur = conn.execute(
            "INSERT INTO fix_branch(finding_id, workorder_ref, repo_path, "
            "branch_name, base_sha, head_sha, patch_digest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (finding, stored_ref, repo_path, branch_name, base_sha, head_sha, digest),
        )
    except sqlite3.IntegrityError:
        raise ValueError(
            f"branch {branch_name!r} in {repo_path!r} is already registered"
        ) from None
    return int(cur.lastrowid)


def register_branch(
    repo_path: str,
    branch_name: str,
    *,
    base: str | None = None,
    finding: int | None = None,
    workorder_ref: str | None = None,
    allow_unresolved: bool = False,
    expected_head_sha: str | None = None,
) -> int:
    """Register one exact branch tip under the shared DB -> Git lock order.

    ``expected_head_sha`` closes the author's publish/register TOCTOU: a
    caller which prepared a specific commit can require that exact live tip.
    """
    repo_path = str(Path(repo_path).resolve())
    branch_ref = f"refs/heads/{branch_name}"
    with dbutil.connect(immediate=True) as conn:
        with branch_ref_lock(repo_path):
            head_sha = _resolve_sha(repo_path, branch_ref)
            if expected_head_sha is not None and head_sha != expected_head_sha:
                raise ValueError(
                    f"branch {branch_name!r} moved before registration: expected "
                    f"{expected_head_sha[:12]}, found {head_sha[:12]}"
                )
            base_ref = base if base is not None else _default_branch(repo_path)
            base_tip = _resolve_sha(repo_path, base_ref)
            base_sha = gitutil.git(repo_path, "merge-base", base_tip, head_sha)
            stored_ref = _resolve_lineage(
                conn,
                workorder_ref=workorder_ref,
                finding=finding,
                allow_unresolved=allow_unresolved,
            )
            row_id = _insert_branch_locked(
                conn,
                repo_path=repo_path,
                branch_name=branch_name,
                base_sha=base_sha,
                head_sha=head_sha,
                finding=finding,
                stored_ref=stored_ref,
            )
            if _resolve_sha(repo_path, branch_ref) != head_sha:
                raise ValueError(
                    f"branch {branch_name!r} moved during registration; no row "
                    "was committed"
                )
            conn.commit()
            return row_id


def _get_row(conn: sqlite3.Connection, fix_branch_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM fix_branch WHERE id=?", (fix_branch_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no fix_branch with id {fix_branch_id}")
    return row


def _row_in(
    conn: sqlite3.Connection, fix_branch_id: int, status: str, what: str
) -> sqlite3.Row:
    row = _get_row(conn, fix_branch_id)
    if row["status"] != status:
        raise ValueError(
            f"only {what}; fix_branch {fix_branch_id} is {row['status']!r}"
        )
    return row


def _set_status(conn: sqlite3.Connection, fix_branch_id: int, status: str) -> None:
    conn.execute(
        "UPDATE fix_branch SET status=?, updated_at=datetime('now') WHERE id=?",
        (status, fix_branch_id),
    )


def _refresh_head_in_transaction(conn, fix_branch_id: int) -> dict:
    """Refresh one branch while caller holds BEGIN IMMEDIATE + branch_ref_lock."""
    _ensure_repair_transition_schema(conn)
    row = _get_row(conn, fix_branch_id)
    _assert_no_open_repair_transition_locked(
        conn, fix_branch_id, operation="refresh the registered head"
    )
    branch_ref = f"refs/heads/{row['branch_name']}"
    new_head = _resolve_sha(row["repo_path"], branch_ref)
    if new_head == row["head_sha"]:
        return dict(row)
    try:
        default_tip = _resolve_sha(row["repo_path"], _default_branch(row["repo_path"]))
        base_sha = gitutil.git(row["repo_path"], "merge-base", default_tip, new_head)
    except ValueError:
        base_sha = gitutil.git(
            row["repo_path"], "merge-base", row["base_sha"], new_head
        )
    _assert_no_merges(row["repo_path"], base_sha, new_head)
    digest = _patch_digest(row["repo_path"], base_sha, new_head)
    sets = [
        "head_sha=?",
        "base_sha=?",
        "patch_digest=?",
        "updated_at=datetime('now')",
    ]
    if row["status"] not in _STATUS_LOCKED:
        sets.append("status='stale'")
    conn.execute(
        f"UPDATE fix_branch SET {', '.join(sets)} WHERE id=?",
        [new_head, base_sha, digest, fix_branch_id],
    )
    return dict(_get_row(conn, fix_branch_id))


def refresh_head(fix_branch_id: int) -> dict:
    """Refresh the registered head under the shared DB→Git lock order."""
    with dbutil.connect(immediate=True) as conn:
        _ensure_repair_transition_schema(conn)
        row = _get_row(conn, fix_branch_id)
        with branch_ref_lock(row["repo_path"]):
            refreshed = _refresh_head_in_transaction(conn, fix_branch_id)
            live = _resolve_sha(
                refreshed["repo_path"],
                f"refs/heads/{refreshed['branch_name']}",
            )
            if live != refreshed["head_sha"]:
                raise RuntimeError(
                    "registered branch moved during head refresh; no database "
                    "projection was committed"
                )
            conn.commit()
    return get_branch(fix_branch_id)


def advance_head(
    fix_branch_id: int,
    *,
    expected_old_sha: str,
    new_head_sha: str,
) -> dict:
    """Advance one registered branch without ever changing its pinned base.

    ``expected_old_sha`` is a compare-and-swap guard on the database row and
    ``new_head_sha`` must already be the exact tip of the registered Git ref.
    The latter ordering is intentional: a process killed after ``git
    update-ref`` but before this call can safely reconcile that crash window by
    calling this function again.  A process killed after the database commit
    can also repeat the call; an already-recorded exact new head is a verified
    no-op.

    Unlike :func:`refresh_head`, this API never consults the default branch and
    never recomputes ``base_sha``.  The new head must be a linear descendant of
    exactly one commit from the expected old head, and the cumulative digest remains
    ``pinned-base..new-head``.
    """
    with dbutil.connect(immediate=True) as conn:
        _ensure_repair_transition_schema(conn)
        _assert_no_open_repair_transition_locked(
            conn, fix_branch_id, operation="advance the registered head"
        )
        row = _get_row(conn, fix_branch_id)
        repo_path = row["repo_path"]
        branch_ref = f"refs/heads/{row['branch_name']}"
        _require_exact_sha(repo_path, new_head_sha)
        ref_head = _resolve_sha(repo_path, branch_ref)
        if ref_head != new_head_sha:
            raise ValueError(
                f"registered ref {branch_ref} is {ref_head[:12]}, not requested "
                f"new head {new_head_sha[:12]}; refusing to reconcile a moved ref"
            )

        _require_single_child(repo_path, new_head_sha, expected_old_sha)

        if row["head_sha"] == new_head_sha:
            # Idempotent recovery after the DB commit.  Re-prove the digest so
            # corrupted or mismatched caller state cannot masquerade as a no-op.
            digest = _patch_digest(repo_path, row["base_sha"], new_head_sha)
            if row["patch_digest"] != digest:
                raise RuntimeError(
                    f"fix_branch {fix_branch_id} already names {new_head_sha[:12]} "
                    "but its cumulative patch digest does not match"
                )
            conn.commit()
            return get_branch(fix_branch_id)

        if row["head_sha"] != expected_old_sha:
            raise ValueError(
                f"fix_branch {fix_branch_id} head is {row['head_sha'][:12]}, not "
                f"expected old head {expected_old_sha[:12]}"
            )
        if row["status"] in _STATUS_LOCKED:
            raise ValueError(
                f"fix_branch {fix_branch_id} is {row['status']!r}; its registered "
                "head cannot advance"
            )
        _assert_no_merges(repo_path, row["base_sha"], new_head_sha)
        digest = _patch_digest(repo_path, row["base_sha"], new_head_sha)
        cur = conn.execute(
            "UPDATE fix_branch SET head_sha=?,patch_digest=?,status='stale',"
            "updated_at=datetime('now') WHERE id=? AND head_sha=? AND base_sha=?",
            (
                new_head_sha,
                digest,
                fix_branch_id,
                expected_old_sha,
                row["base_sha"],
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError(
                f"fix_branch {fix_branch_id} changed during its atomic head advance"
            )
        conn.commit()
    return get_branch(fix_branch_id)


def _repair_transition_locked(
    conn: sqlite3.Connection,
    *,
    transition_id: int | None = None,
    fix_branch_id: int | None = None,
    source_validation_id: int | None = None,
) -> dict | None:
    selectors = [
        transition_id is not None,
        fix_branch_id is not None,
        source_validation_id is not None,
    ]
    if sum(selectors) != 1:
        raise ValueError("select a repair transition by exactly one identity")
    if transition_id is not None:
        where, value = "t.id=?", transition_id
    elif source_validation_id is not None:
        where, value = "t.source_validation_id=?", source_validation_id
    else:
        where, value = "t.fix_branch_id=?", fix_branch_id
    row = conn.execute(
        "SELECT t.*,e.kind AS terminal_kind,e.authoring_id AS terminal_authoring_id,"
        "e.detail AS terminal_detail,e.created_at AS terminal_created_at "
        "FROM fix_branch_repair_transition t "
        "LEFT JOIN fix_branch_repair_transition_event e ON e.transition_id=t.id "
        f"WHERE {where} ORDER BY t.id DESC LIMIT 1",
        (value,),
    ).fetchone()
    return _transition_dict(row) if row is not None else None


def get_repair_transition(
    *,
    transition_id: int | None = None,
    fix_branch_id: int | None = None,
    source_validation_id: int | None = None,
) -> dict | None:
    """Read one immutable prepared repair and its optional terminal event."""
    with dbutil.connect() as conn:
        _ensure_repair_transition_schema(conn)
        return _repair_transition_locked(
            conn,
            transition_id=transition_id,
            fix_branch_id=fix_branch_id,
            source_validation_id=source_validation_id,
        )


def _open_repair_transition_locked(
    conn: sqlite3.Connection, fix_branch_id: int
) -> dict | None:
    row = conn.execute(
        "SELECT t.*,NULL AS terminal_kind,NULL AS terminal_authoring_id,"
        "NULL AS terminal_detail,NULL AS terminal_created_at "
        "FROM fix_branch_repair_transition t "
        "LEFT JOIN fix_branch_repair_transition_event e ON e.transition_id=t.id "
        "WHERE t.fix_branch_id=? AND e.id IS NULL ORDER BY t.id DESC LIMIT 1",
        (fix_branch_id,),
    ).fetchone()
    return _transition_dict(row) if row is not None else None


def _assert_no_open_repair_transition_locked(
    conn: sqlite3.Connection,
    fix_branch_id: int,
    *,
    operation: str,
    permitted_transition_id: int | None = None,
) -> None:
    transition = _open_repair_transition_locked(conn, fix_branch_id)
    if transition is None or transition["id"] == permitted_transition_id:
        return
    raise ValueError(
        f"cannot {operation} fix_branch {fix_branch_id}: prepared repair "
        f"transition {transition['id']} reserves validation and head writes until "
        "it is finalized or explicitly aborted"
    )


def _assert_current_failed_source_locked(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    source_validation_id: int,
    expected_old_sha: str,
) -> sqlite3.Row:
    validation = conn.execute(
        "SELECT * FROM fix_branch_validation WHERE id=?",
        (source_validation_id,),
    ).fetchone()
    if validation is None:
        raise LookupError(f"no fix_branch_validation with id {source_validation_id}")
    if (
        int(validation["fix_branch_id"]) != int(row["id"])
        or bool(validation["passed"])
        or validation["tested_sha"] != expected_old_sha
    ):
        raise ValueError(
            f"validation {source_validation_id} is not failed evidence for "
            f"fix_branch {row['id']} head {expected_old_sha[:12]}"
        )
    latest = conn.execute(
        "SELECT * FROM fix_branch_validation WHERE fix_branch_id=? "
        "AND tested_sha=? AND green_cmd IS ? ORDER BY id DESC LIMIT 1",
        (row["id"], expected_old_sha, validation["green_cmd"]),
    ).fetchone()
    if (
        row["head_sha"] != expected_old_sha
        or row["status"] != "failed"
        or latest is None
        or latest["tested_sha"] != expected_old_sha
        or bool(latest["passed"])
    ):
        raise ValueError(
            f"fix_branch {row['id']} no longer has a latest failed validation "
            f"for exact head {expected_old_sha[:12]}"
        )
    return validation


def prepare_failed_head_advance(
    fix_branch_id: int,
    *,
    source_validation_id: int,
    expected_old_sha: str,
    new_head_sha: str,
    patch_digest: str,
    backend: str,
    contract_digest: str,
    provenance: dict,
) -> dict:
    """Durably prepare the exact repair contract before any branch ref move.

    This is the cross-store recovery anchor.  Once committed, validation and
    general head writers are reserved until an append-only terminal event is
    recorded.  An identical retry gets the original row; a changed backend,
    provenance, source, or commit can never overwrite or relabel it.
    """
    if backend not in ("fixture", "command"):
        raise ValueError(f"unsupported repair backend {backend!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", contract_digest):
        raise ValueError("contract_digest must be 64 lowercase hex characters")
    if not re.fullmatch(r"[0-9a-f]{64}", patch_digest):
        raise ValueError("patch_digest must be 64 lowercase hex characters")
    if not isinstance(provenance, dict):
        raise ValueError("repair provenance must be a JSON object")
    provenance_json = json.dumps(provenance, sort_keys=True, separators=(",", ":"))

    with dbutil.connect(immediate=True) as conn:
        _ensure_repair_transition_schema(conn)
        row = _get_row(conn, fix_branch_id)
        with branch_ref_lock(row["repo_path"]):
            existing = _repair_transition_locked(
                conn, source_validation_id=source_validation_id
            )
            expected = {
                "fix_branch_id": fix_branch_id,
                "source_validation_id": source_validation_id,
                "base_sha": row["base_sha"],
                "old_head_sha": expected_old_sha,
                "new_head_sha": new_head_sha,
                "patch_digest": patch_digest,
                "backend": backend,
                "contract_digest": contract_digest,
                "provenance": provenance,
            }
            if existing is not None:
                if any(existing[key] != value for key, value in expected.items()):
                    raise ValueError(
                        f"source validation {source_validation_id} already has a "
                        "different immutable prepared repair contract"
                    )
                conn.commit()
                return existing

            _assert_no_open_repair_transition_locked(
                conn, fix_branch_id, operation="prepare another repair"
            )
            _assert_current_failed_source_locked(
                conn,
                row,
                source_validation_id=source_validation_id,
                expected_old_sha=expected_old_sha,
            )
            _require_exact_sha(row["repo_path"], new_head_sha)
            _require_single_child(row["repo_path"], new_head_sha, expected_old_sha)
            actual_digest = _patch_digest(
                row["repo_path"], row["base_sha"], new_head_sha
            )
            if actual_digest != patch_digest:
                raise ValueError("prepared repair patch_digest does not match Git")
            branch_ref = f"refs/heads/{row['branch_name']}"
            ref_head = _resolve_sha(row["repo_path"], branch_ref)
            if ref_head != expected_old_sha:
                raise ValueError(
                    "branch ref compare-and-swap failed before repair "
                    f"preparation: registered ref is {ref_head[:12]}, "
                    f"not exact failed head {expected_old_sha[:12]}"
                )
            anchor_ref = repair_anchor_ref(contract_digest)
            anchor_head = _resolve_sha(row["repo_path"], anchor_ref)
            if anchor_head != new_head_sha:
                raise ValueError(
                    f"prepared repair anchor {anchor_ref} is "
                    f"{anchor_head[:12]}, not contract commit "
                    f"{new_head_sha[:12]}"
                )
            cur = conn.execute(
                "INSERT INTO fix_branch_repair_transition("
                "fix_branch_id,source_validation_id,base_sha,old_head_sha,"
                "new_head_sha,patch_digest,backend,contract_digest,provenance) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    fix_branch_id,
                    source_validation_id,
                    row["base_sha"],
                    expected_old_sha,
                    new_head_sha,
                    patch_digest,
                    backend,
                    contract_digest,
                    provenance_json,
                ),
            )
            transition = _repair_transition_locked(
                conn, transition_id=int(cur.lastrowid)
            )
            conn.commit()
            return transition


def _finalize_repair_transition_locked(
    conn: sqlite3.Connection,
    transition_id: int,
    *,
    authoring_id: int,
) -> bool:
    """Append terminal success in the same transaction as DB/provenance advance."""
    transition = _repair_transition_locked(conn, transition_id=transition_id)
    if transition is None:
        raise LookupError(f"no repair transition with id {transition_id}")
    if transition["terminal_kind"] is not None:
        if (
            transition["terminal_kind"] == "finalized"
            and int(transition["terminal_authoring_id"]) == authoring_id
        ):
            return True
        raise ValueError(
            f"repair transition {transition_id} already terminated as "
            f"{transition['terminal_kind']!r}"
        )
    branch = _get_row(conn, int(transition["fix_branch_id"]))
    authoring = conn.execute(
        "SELECT * FROM branch_authoring WHERE id=?", (authoring_id,)
    ).fetchone()
    if (
        branch["base_sha"] != transition["base_sha"]
        or branch["head_sha"] != transition["new_head_sha"]
        or branch["patch_digest"] != transition["patch_digest"]
        or authoring is None
        or int(authoring["fix_branch_id"]) != int(transition["fix_branch_id"])
        or authoring["backend"] != transition["backend"]
        or authoring["base_sha"] != transition["base_sha"]
        or authoring["head_sha"] != transition["new_head_sha"]
        or authoring["patch_digest"] != transition["patch_digest"]
        or json.loads(authoring["provenance"] or "{}") != transition["provenance"]
    ):
        raise RuntimeError(
            f"repair transition {transition_id} cannot finalize over divergent "
            "branch or authoring provenance"
        )
    conn.execute(
        "INSERT INTO fix_branch_repair_transition_event("
        "transition_id,kind,authoring_id,detail) VALUES (?,'finalized',?,'')",
        (transition_id, authoring_id),
    )
    return False


def abort_repair_transition(transition_id: int, *, detail: str) -> dict:
    """Explicitly abandon a prepared repair only while both stores remain old."""
    reason = str(detail).strip()
    if not reason or len(reason) > 1000:
        raise ValueError("abort detail must contain 1..1000 characters")
    with dbutil.connect(immediate=True) as conn:
        _ensure_repair_transition_schema(conn)
        transition = _repair_transition_locked(conn, transition_id=transition_id)
        if transition is None:
            raise LookupError(f"no repair transition with id {transition_id}")
        row = _get_row(conn, int(transition["fix_branch_id"]))
        with branch_ref_lock(row["repo_path"]):
            if transition["terminal_kind"] is not None:
                return transition
            ref_head = _resolve_sha(
                row["repo_path"], f"refs/heads/{row['branch_name']}"
            )
            if (
                row["head_sha"] != transition["old_head_sha"]
                or ref_head != transition["old_head_sha"]
            ):
                raise ValueError(
                    f"repair transition {transition_id} cannot be aborted after "
                    "either Git or the branch registry advanced"
                )
            conn.execute(
                "INSERT INTO fix_branch_repair_transition_event("
                "transition_id,kind,authoring_id,detail) "
                "VALUES (?,'aborted',NULL,?)",
                (transition_id, reason),
            )
            conn.commit()
            anchor_ref = repair_anchor_ref(transition["contract_digest"])
            try:
                anchor_head = _resolve_sha(row["repo_path"], anchor_ref)
            except ValueError:
                anchor_head = None
            if anchor_head == transition["new_head_sha"]:
                gitutil.git(
                    row["repo_path"],
                    "update-ref",
                    "-d",
                    anchor_ref,
                    transition["new_head_sha"],
                )
    return get_repair_transition(transition_id=transition_id)


def _advance_failed_head_locked(
    conn: sqlite3.Connection,
    fix_branch_id: int,
    *,
    source_validation_id: int,
    expected_old_sha: str,
    new_head_sha: str,
    repair_transition_id: int | None = None,
) -> dict:
    """Advance a failed head while ``conn`` holds SQLite's write lock.

    The validation check and Git compare-and-swap deliberately happen inside
    the same ``BEGIN IMMEDIATE`` transaction as the registered-head update.
    Therefore a validation which starts first can invalidate the repair, while
    one which starts later observes the new head and cannot record a verdict
    for the superseded source SHA.
    """
    if not conn.in_transaction:
        raise RuntimeError("failed-head advance requires an active transaction")

    _ensure_repair_transition_schema(conn)
    _assert_no_open_repair_transition_locked(
        conn,
        fix_branch_id,
        operation="advance the failed head",
        permitted_transition_id=repair_transition_id,
    )
    row = _get_row(conn, fix_branch_id)
    if repair_transition_id is not None:
        transition = _repair_transition_locked(conn, transition_id=repair_transition_id)
        if (
            transition is None
            or transition["terminal_kind"] is not None
            or int(transition["fix_branch_id"]) != fix_branch_id
            or int(transition["source_validation_id"]) != source_validation_id
            or transition["base_sha"] != row["base_sha"]
            or transition["old_head_sha"] != expected_old_sha
            or transition["new_head_sha"] != new_head_sha
        ):
            raise ValueError(
                f"repair transition {repair_transition_id} does not authorize "
                "this exact failed-head advance"
            )
    repo_path = row["repo_path"]
    branch_ref = f"refs/heads/{row['branch_name']}"
    _require_exact_sha(repo_path, new_head_sha)
    _require_single_child(repo_path, new_head_sha, expected_old_sha)

    ref_head = _resolve_sha(repo_path, branch_ref)
    if row["head_sha"] == new_head_sha:
        if ref_head != new_head_sha:
            raise ValueError(
                f"registered ref {branch_ref} is {ref_head[:12]}, but the database "
                f"already names repaired head {new_head_sha[:12]}"
            )
        digest = _patch_digest(repo_path, row["base_sha"], new_head_sha)
        if row["patch_digest"] != digest:
            raise RuntimeError(
                f"fix_branch {fix_branch_id} already names {new_head_sha[:12]} "
                "but its cumulative patch digest does not match"
            )
        return {
            "head_sha": new_head_sha,
            "patch_digest": digest,
            "ref_recovered": True,
        }

    _assert_current_failed_source_locked(
        conn,
        row,
        source_validation_id=source_validation_id,
        expected_old_sha=expected_old_sha,
    )
    if ref_head not in (expected_old_sha, new_head_sha):
        raise ValueError(
            f"branch ref compare-and-swap failed: expected old head "
            f"{expected_old_sha[:12]} or recoverable new head "
            f"{new_head_sha[:12]}, found {ref_head[:12]}"
        )

    _assert_no_merges(repo_path, row["base_sha"], new_head_sha)
    digest = _patch_digest(repo_path, row["base_sha"], new_head_sha)
    ref_recovered = ref_head == new_head_sha
    if not ref_recovered:
        try:
            gitutil.git(
                repo_path,
                "update-ref",
                branch_ref,
                new_head_sha,
                expected_old_sha,
            )
        except ValueError as exc:
            actual = _resolve_sha(repo_path, branch_ref)
            if actual != new_head_sha:
                raise ValueError(
                    f"branch ref compare-and-swap failed: expected "
                    f"{expected_old_sha[:12]}, found {actual[:12]}"
                ) from exc
            ref_recovered = True

    cur = conn.execute(
        "UPDATE fix_branch SET head_sha=?,patch_digest=?,status='stale',"
        "updated_at=datetime('now') WHERE id=? AND head_sha=? AND base_sha=? "
        "AND status='failed'",
        (
            new_head_sha,
            digest,
            fix_branch_id,
            expected_old_sha,
            row["base_sha"],
        ),
    )
    if cur.rowcount != 1:
        raise RuntimeError(
            f"fix_branch {fix_branch_id} changed during its atomic failed-head advance"
        )
    return {
        "head_sha": new_head_sha,
        "patch_digest": digest,
        "ref_recovered": ref_recovered,
    }


def advance_failed_head(
    fix_branch_id: int,
    *,
    source_validation_id: int,
    expected_old_sha: str,
    new_head_sha: str,
    repair_transition_id: int | None = None,
) -> dict:
    """Finalize a durably prepared exact failed-head CAS.

    A provenance-free public CAS would bypass the durable recovery contract.
    Callers must name the immutable prepared transition that authorizes this
    exact source/old/new tuple. Repair authoring normally uses the locked helper
    so provenance and the terminal event share this database transaction.
    """
    if repair_transition_id is None:
        raise ValueError(
            "failed-head advance requires an immutable prepared repair transition"
        )
    with dbutil.connect(immediate=True) as conn:
        _ensure_repair_transition_schema(conn)
        row = _get_row(conn, fix_branch_id)
        with branch_ref_lock(row["repo_path"]):
            _advance_failed_head_locked(
                conn,
                fix_branch_id,
                source_validation_id=source_validation_id,
                expected_old_sha=expected_old_sha,
                new_head_sha=new_head_sha,
                repair_transition_id=repair_transition_id,
            )
            actual = _resolve_sha(row["repo_path"], f"refs/heads/{row['branch_name']}")
            if actual != new_head_sha:
                raise RuntimeError(
                    f"registered ref moved to {actual[:12]} before failed-head "
                    f"advance could commit {new_head_sha[:12]}"
                )
            conn.commit()
            committed = _resolve_sha(
                row["repo_path"], f"refs/heads/{row['branch_name']}"
            )
            if committed != new_head_sha:
                raise RuntimeError(
                    f"non-cooperating external writer moved registered ref to "
                    f"{committed[:12]} immediately after head advance"
                )
    return get_branch(fix_branch_id)


def record_validation(
    fix_branch_id: int,
    tested_sha: str,
    *,
    passed: bool,
    red_cmd: str | None = None,
    red_intended: int | None = None,
    red_observed: int | None = None,
    green_cmd: str | None = None,
    green_total: int | None = None,
    green_passed: int | None = None,
    guard_total: int | None = None,
    guard_passed: int | None = None,
    log_digest: str | None = None,
    environment_digest: str | None = None,
    environment_json: str | None = None,
    before_insert_locked=None,
    after_insert_locked=None,
) -> int:
    """Atomically bind a verdict and status to the exact registered head.

    The write lock precedes the head read so a repair cannot advance between
    the exact-head check and the validation/status writes.
    """
    if (environment_digest is None) != (environment_json is None):
        raise ValueError(
            "environment_digest and environment_json must either both be "
            "recorded or both be absent for a legacy validation"
        )
    if environment_digest is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", environment_digest):
            raise ValueError(
                "environment_digest must be exactly 64 lowercase hex characters"
            )
        try:
            parsed_environment = json.loads(environment_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("environment_json must be valid JSON") from exc
        if not isinstance(parsed_environment, dict):
            raise ValueError("environment_json must encode a JSON object")
        calculated = hashlib.sha256(environment_json.encode("utf-8")).hexdigest()
        if calculated != environment_digest:
            raise ValueError(
                "environment_digest does not match sha256(environment_json)"
            )
    with dbutil.connect(immediate=True) as conn, ExitStack() as locks:
        _ensure_validation_schema(conn)
        _ensure_repair_transition_schema(conn)
        _assert_no_open_repair_transition_locked(
            conn, fix_branch_id, operation="record validation for"
        )
        row = _get_row(conn, fix_branch_id)
        locks.enter_context(branch_ref_lock(row["repo_path"]))
        branch_ref = f"refs/heads/{row['branch_name']}"
        if _resolve_sha(row["repo_path"], branch_ref) != row["head_sha"]:
            raise ValueError(
                f"branch moved during validation of fix_branch {fix_branch_id}; "
                "refresh and validate its current head"
            )
        if tested_sha != row["head_sha"]:
            raise ValueError(
                f"tested_sha {tested_sha[:12]} does not match current head "
                f"{row['head_sha'][:12]} for fix_branch {fix_branch_id} — "
                "the branch moved; refresh and re-validate"
            )
        if before_insert_locked is not None:
            _invoke_transaction_callback(conn, before_insert_locked)
        cur = conn.execute(
            "INSERT INTO fix_branch_validation(fix_branch_id, tested_sha, "
            "red_cmd, red_intended, red_observed, green_cmd, green_total, "
            "green_passed, guard_total, guard_passed, passed, log_digest, "
            "environment_digest, environment_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                fix_branch_id,
                tested_sha,
                red_cmd,
                red_intended,
                red_observed,
                green_cmd,
                green_total,
                green_passed,
                guard_total,
                guard_passed,
                1 if passed else 0,
                log_digest,
                environment_digest,
                environment_json,
            ),
        )
        if after_insert_locked is not None:
            _invoke_transaction_callback(conn, after_insert_locked, int(cur.lastrowid))
        if row["status"] not in _STATUS_LOCKED:
            effective = _effective_validation(conn, fix_branch_id, tested_sha)
            _set_status(conn, fix_branch_id, "validated" if effective["passed"] else "failed")
        if _resolve_sha(row["repo_path"], branch_ref) != tested_sha:
            raise ValueError(
                f"branch moved during validation of fix_branch {fix_branch_id}; "
                "validation, evidence and status were rolled back"
            )
        conn.commit()
        return cur.lastrowid


def _effective_validation(conn, fix_branch_id, head_sha):
    """Latest result per check; unresolved failures dominate passes."""
    return conn.execute(
        "SELECT * FROM fix_branch_validation WHERE id IN ("
        "SELECT MAX(id) FROM fix_branch_validation "
        "WHERE fix_branch_id=? AND tested_sha=? GROUP BY green_cmd"
        ") ORDER BY passed ASC, id DESC LIMIT 1",
        (fix_branch_id, head_sha),
    ).fetchone()


def current_validation(fix_branch_id: int) -> dict | None:
    """Effective validation of the current head, preserving failed checks."""
    with dbutil.connect() as conn:
        _ensure_validation_schema(conn)
        row = _get_row(conn, fix_branch_id)
        v = _effective_validation(conn, fix_branch_id, row["head_sha"])
        return dict(v) if v is not None else None


def reuse_validation(
    fix_branch_id: int,
    *,
    green_cmd: str,
    before_reuse_locked=None,
    after_reuse_locked=None,
    environment_digest: str,
) -> dict | None:
    """Reuse the newest exact validation and project its result onto the branch.

    Identity is the registered current head, canonical command JSON, and
    environment digest. Both passes and failures are reusable. A legacy NULL
    digest never matches, so it is conservatively rerun. No validation row is
    appended: callers expose the source row id as reuse provenance instead.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", environment_digest):
        raise ValueError(
            "environment_digest must be exactly 64 lowercase hex characters"
        )
    with dbutil.connect() as conn, ExitStack() as locks:
        _ensure_validation_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        _ensure_repair_transition_schema(conn)
        _assert_no_open_repair_transition_locked(
            conn, fix_branch_id, operation="reuse validation for"
        )
        branch = _get_row(conn, fix_branch_id)
        locks.enter_context(branch_ref_lock(branch["repo_path"]))
        branch_ref = f"refs/heads/{branch['branch_name']}"
        if _resolve_sha(branch["repo_path"], branch_ref) != branch["head_sha"]:
            raise ValueError(
                f"branch moved before validation reuse for fix_branch {fix_branch_id}; "
                "refresh and re-validate"
            )
        if before_reuse_locked is not None:
            _invoke_transaction_callback(conn, before_reuse_locked)
        validation = conn.execute(
            "SELECT * FROM fix_branch_validation "
            "WHERE fix_branch_id=? AND tested_sha=? AND green_cmd=? "
            "AND environment_digest=? ORDER BY id DESC LIMIT 1",
            (
                fix_branch_id,
                branch["head_sha"],
                green_cmd,
                environment_digest,
            ),
        ).fetchone()
        if validation is None:
            return None
        if after_reuse_locked is not None:
            _invoke_transaction_callback(conn, after_reuse_locked, dict(validation))
        if branch["status"] not in _STATUS_LOCKED:
            effective = _effective_validation(conn, fix_branch_id, branch["head_sha"])
            _set_status(
                conn,
                fix_branch_id,
                "validated" if effective["passed"] else "failed",
            )
        if _resolve_sha(branch["repo_path"], branch_ref) != branch["head_sha"]:
            raise ValueError(
                f"branch moved during validation reuse for fix_branch {fix_branch_id}; "
                "evidence and status were rolled back"
            )
        conn.commit()
        return dict(validation)


def record_review(
    fix_branch_id: int,
    *,
    reviewer: str,
    decision: str,
    rationale: str = "",
    identity_source: str | None = None,
) -> dict:
    """Atomically bind policy, event, review and status to one live Git head.

    ``approve`` requires the latest result of every check on that head to pass.
    Every decision holds the shared repo-ref lock and re-resolves immediately
    before commit, so even a non-cooperating Git writer cannot make a stale
    review current. A refusal rolls back the audit event, review and status.
    """
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}, got {decision!r}")

    reviewer = _authoritative_actor(reviewer, action="branch review")
    source = _identity_source(identity_source)
    from bin import approvals

    with dbutil.connect(immediate=True) as conn:
        _ensure_validation_schema(conn)
        _ensure_repair_transition_schema(conn)
        row = _get_row(conn, fix_branch_id)
        _assert_no_open_repair_transition_locked(
            conn, fix_branch_id, operation="review"
        )
        head_sha = row["head_sha"]
        branch_name = row["branch_name"]
        branch_ref = f"refs/heads/{branch_name}"
        approval_event_id: int | None = None

        with branch_ref_lock(row["repo_path"]):
            if _resolve_sha(row["repo_path"], branch_ref) != head_sha:
                raise ValueError(
                    f"branch moved during approval of fix_branch {fix_branch_id}; "
                    "refresh and validate its current head"
                )
            if decision == "approve":
                validation = _effective_validation(conn, fix_branch_id, head_sha)
                if validation is None or validation["passed"] != 1:
                    raise ValueError(
                        f"approve requires a passed validation of the CURRENT head "
                        f"{head_sha[:12]} for fix_branch {fix_branch_id}; none exists "
                        "(validate the branch, or refresh if it moved)"
                    )
                workflow_id = f"branchfix:{branch_name}:{head_sha[:12]}"
                authorization_target = f"branchfix:{branch_name}"
                policy_id = approvals._authorize_in(
                    conn, reviewer, authorization_target
                )
                approval_event_id = approvals._record_event_in(
                    conn,
                    workflow_id=workflow_id,
                    decision=approvals.APPROVE,
                    approver=reviewer,
                    reason=rationale or f"approve fix_branch {fix_branch_id}",
                    policy_id=policy_id,
                    identity_source=source,
                )
            cur = conn.execute(
                "INSERT INTO fix_branch_review(fix_branch_id, tested_sha, "
                "reviewer, identity_source, decision, rationale, approval_event_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    fix_branch_id,
                    head_sha,
                    reviewer,
                    source,
                    decision,
                    rationale,
                    approval_event_id,
                ),
            )
            new_status = {
                "approve": "approved",
                "reject": "rejected",
            }.get(decision)
            if new_status:
                _set_status(conn, fix_branch_id, new_status)
            if _resolve_sha(row["repo_path"], branch_ref) != head_sha:
                raise ValueError(
                    f"branch moved during approval of fix_branch {fix_branch_id}; "
                    "policy, event, review and status were rolled back"
                )
            review_id = int(cur.lastrowid)
            conn.commit()
    return {
        "review_id": review_id,
        "decision": decision,
        "tested_sha": head_sha,
        "approval_event_id": approval_event_id,
    }


def mark_shipped(fix_branch_id: int) -> None:
    """'approved' -> terminal 'shipped'; any other status is refused."""
    with dbutil.connect() as conn:
        _row_in(
            conn, fix_branch_id, "approved", "an approved branch can be marked shipped"
        )
        _set_status(conn, fix_branch_id, "shipped")
        conn.commit()


def mark_shipping(
    fix_branch_id: int,
    *,
    workflow_id: str,
    tested_sha: str,
    requested_by: str,
    approval_review_id: int | None = None,
    validation_id: int | None = None,
) -> int:
    """Accepted ship START: 'approved' -> 'shipping' plus one immutable fix_branch_ship row binding workflow_id to the tested SHA. Returns the ship row id."""
    with dbutil.connect() as conn:
        _row_in(
            conn, fix_branch_id, "approved", "an approved branch can start shipping"
        )
        cur = conn.execute(
            "INSERT INTO fix_branch_ship(fix_branch_id, workflow_id, "
            "tested_sha, requested_by, approval_review_id, validation_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                fix_branch_id,
                workflow_id,
                tested_sha,
                requested_by,
                approval_review_id,
                validation_id,
            ),
        )
        _set_status(conn, fix_branch_id, "shipping")
        conn.commit()
        return cur.lastrowid


def latest_ship(fix_branch_id: int) -> dict | None:
    """Most recent fix_branch_ship row, or None."""
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM fix_branch_ship WHERE fix_branch_id=? "
            "ORDER BY id DESC LIMIT 1",
            (fix_branch_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def set_ship_outcome(fix_branch_id: int, outcome: str) -> None:
    """'shipping' -> 'shipped' | 'rolled-back' (writer: branch_ship.sync_completion)."""
    if outcome not in ("shipped", "rolled-back"):
        raise ValueError(
            f"ship outcome must be 'shipped' or 'rolled-back', got {outcome!r}"
        )
    with dbutil.connect() as conn:
        _row_in(
            conn,
            fix_branch_id,
            "shipping",
            "a shipping branch can record a ship outcome",
        )
        _set_status(conn, fix_branch_id, outcome)
        conn.commit()


def list_branches(
    *, finding: int | None = None, status: str | None = None
) -> list[dict]:
    q = "SELECT * FROM fix_branch WHERE 1=1"
    args: tuple = ()
    if finding is not None:
        q += " AND finding_id=?"
        args += (finding,)
    if status is not None:
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}; expected one of {STATUSES}")
        q += " AND status=?"
        args += (status,)
    q += " ORDER BY repo_path, branch_name"
    with dbutil.connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def get_branch(fix_branch_id: int) -> dict:
    """fix_branch with validations, reviews and ``current_validation`` attached."""
    with dbutil.connect() as conn:
        _ensure_validation_schema(conn)
        d = dict(_get_row(conn, fix_branch_id))
        d["validations"], d["reviews"] = (
            [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM {table} WHERE fix_branch_id=? ORDER BY id",
                    (fix_branch_id,),
                ).fetchall()
            ]
            for table in ("fix_branch_validation", "fix_branch_review")
        )
        cv = _effective_validation(conn, fix_branch_id, d["head_sha"])
        d["current_validation"] = dict(cv) if cv is not None else None
    diff_path = _diffs_dir() / f"{d['patch_digest']}.patch"
    try:
        d["diff"] = diff_path.read_text(errors="replace")
    except OSError:
        d["diff"] = None
    d["changed_files"] = _changed_files(d["repo_path"], d["base_sha"], d["head_sha"])
    return d


def main(argv: list[str] | None = None) -> int:
    ident = ("--id", {"type": int, "required": True})
    p = subcommands(
        __doc__.splitlines()[0],
        [
            (
                "register",
                [
                    "--repo",
                    "--branch",
                    ("--base", {}),
                    ("--finding", {"type": int}),
                    ("--workorder-ref", {}),
                    (
                        "--allow-unresolved",
                        {"action": "store_true", "help": ALLOW_UNRESOLVED_HELP},
                    ),
                ],
            ),
            ("list", [("--finding", {"type": int}), ("--status", {})]),
            ("get", [ident]),
            ("refresh", [ident]),
            (
                "validate",
                [
                    ident,
                    "--red-cmd",
                    "--green-cmd",
                    ("--guard-cmd", {}),
                    ("--scratch-dir", {}),
                    (
                        "--expected",
                        {
                            "help": "pin exact leg counts, e.g. 'red=1/1,green=30/30,guard=5/5' — "
                            "any parsed-counter drift fails the leg with COUNTER-MISMATCH"
                        },
                    ),
                    (
                        "--no-standing",
                        {
                            "action": "store_true",
                            "help": "validate WITHOUT the tournament return edge, even for a "
                            "dispatched branch: no ranking evidence row is written",
                        },
                    ),
                ],
            ),
            (
                "review",
                [
                    ident,
                    "--reviewer",
                    ("--decision", {"required": True, "choices": DECISIONS}),
                    ("--rationale", {"default": ""}),
                ],
            ),
        ],
        prog="fix_branches.py",
    )
    args = p.parse_args(argv)
    cmd = args.cmd

    if cmd == "register":
        init()
        dbutil.print_json(
            {
                "id": register_branch(
                    args.repo,
                    args.branch,
                    base=args.base,
                    finding=args.finding,
                    workorder_ref=args.workorder_ref,
                    allow_unresolved=args.allow_unresolved,
                )
            }
        )
    elif cmd == "list":
        dbutil.print_json(list_branches(finding=args.finding, status=args.status))
    elif cmd == "get":
        dbutil.print_json(get_branch(args.id))
    elif cmd == "refresh":
        dbutil.print_json(refresh_head(args.id))
    elif cmd == "validate":
        p.error(
            "host-shell validation is retired; use the campaign/UI "
            "deterministic microVM validator"
        )
    elif cmd == "review":
        dbutil.print_json(
            record_review(
                args.id,
                reviewer=args.reviewer,
                decision=args.decision,
                rationale=args.rationale,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
