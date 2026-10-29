#!/usr/bin/env python3
"""Validate ONE fix branch at ONE exact SHA in an isolated detached git
worktree (never the main worktree or a merged tree).

1. ``git worktree add --detach <scratch>/<dir> <head_sha>`` at the registered head.
2. Run red / green / guard INSIDE the worktree. Output convention:
     red_cmd   prints ``RED <observed>/<intended>``
     green_cmd prints ``GREEN <passed>/<total>``
     guard_cmd prints ``GUARD <passed>/<total>``   (optional)
   passed = every present leg reports full counts with nonzero denominators.
3. Combined stdout+stderr of all legs is stored via bin.catalog.cas_write
   ($DATA_TOURNAMENTS_HOME/cas/sha256/...); digest in
   fix_branch_validation.log_digest.
4. fix_branch_validation.tested_sha = the worktree's ``git rev-parse HEAD``,
   not the DB value; fix_branch.status flips to validated/failed.
5. ALWAYS ``git worktree remove --force`` in a finally block. Never merges.
6. With a ``standing`` (the return edge of
   docs/design/priority-tournament.md) the outcome is appended as ranking
   evidence keyed to the item's pair_keys: inert labelled examples for
   bin/optimize.py. An unavailable edge DEGRADES (a byed item has no pair
   key: join_status='no-pair-keys' + join_detail); a WRONG one is REFUSED
   (a pair key that is not a sha256 pair identity or names no judged pair,
   a standing with no pool, a branch with no work order).
"""

from __future__ import annotations

import fnmatch
import hashlib
import posixpath
import re
import shlex
import subprocess
import sqlite3
import sys
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable, NamedTuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, fix_branches, gitutil
from bin.branch_author import (
    _assert_repo_checkout_safe,
    _capture_worktree_git,
    _git_env,
    _worktree_git,
)
from bin.workorder import TournamentStanding

_LINE_RE = {
    kind: re.compile(rf"^{kind}\s+(\d+)/(\d+)\s*$", re.MULTILINE)
    for kind in ("RED", "GREEN", "GUARD")
}

DEFAULT_PROTECTED_GLOBS = [
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain.toml",
    "build.rs",
    ".cargo/config",
    ".cargo/config.toml",
    "conftest.py",
    "pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "package.json",
    "package-lock.json",
    "yarn.lock",
]

MAX_PROTECTED_PATHS = 200

_TEST_NAME_RE = re.compile(r"--test[\s=]+['\"]?([A-Za-z0-9_.-]+)")


def _is_generated_api_report(path: str) -> bool:
    """API Extractor-style report directly below any repository etc directory."""
    parts = path.split("/")
    return len(parts) >= 2 and parts[-2] == "etc" and parts[-1].endswith(".api.md")


def _normalize_rel(token: str) -> str | None:
    """Worktree-relative path for a command token, or None (absolute, PATH
    program, escapes the tree).
    """
    if not token or token[0] in "-/~":
        return None
    norm = posixpath.normpath(token)
    return None if norm.startswith("..") or norm in (".", "") else norm


def _git_raw(repo_path: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo_path),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "commit.gpgSign=false",
            *args,
        ],
        capture_output=True,
        env=_git_env(),
        check=False,
    )


def _base_tree_paths(repo_path: str, base_sha: str) -> list[str]:
    """NUL-safe BASE paths; fail closed when Git cannot enumerate them."""
    proc = _git_raw(repo_path, "ls-tree", "-r", "-z", "--name-only", base_sha)
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            f"cannot enumerate BASE tree {base_sha}: {detail or 'git ls-tree failed'}"
        )
    return [
        raw.decode("utf-8", errors="surrogateescape")
        for raw in proc.stdout.split(b"\0")
        if raw
    ]


def _object_type_at(repo_path: str, sha: str, path: str) -> str | None:
    """Git object type at ``sha:path``; ``None`` when the path is absent."""
    proc = _git_raw(repo_path, "cat-file", "-t", f"{sha}:{path}")
    if proc.returncode:
        return None
    return proc.stdout.decode("ascii", errors="replace").strip()


def _is_file_at(repo_path: str, sha: str, path: str) -> bool:
    """True only for blobs (regular files and symlinks), never trees."""
    return _object_type_at(repo_path, sha, path) == "blob"


def _default_protected(repo_path: str, base_sha: str, cmds: list[str]) -> list[str]:
    """Worktree-relative script paths in the red/green/guard command tokens
    that are FILES in the BASE tree. PATH programs, absolute paths and directory
    operands such as ``test/`` are skipped.
    """
    protected: list[str] = []
    for cmd in cmds:
        if not cmd:
            continue
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        for token in tokens:
            rel = _normalize_rel(token)
            if rel and rel not in protected and _is_file_at(repo_path, base_sha, rel):
                protected.append(rel)
    return protected


def _show_at_base(repo_path: str, base_sha: str, path: str) -> str:
    """``git show base:path`` decoded leniently; '' when unreadable."""
    proc = _git_raw(repo_path, "show", f"{base_sha}:{path}")
    return "" if proc.returncode else proc.stdout.decode("utf-8", errors="replace")


def _content_path_tokens(content: str):
    """Normalized relative path tokens in a script's content (split on
    whitespace/quotes/'=', keep tokens with '/' or an extension); existence
    is the caller's check.
    """
    for token in re.split(r"[\s'\"=;|&()<>`]+", content):
        if not token or ("/" not in token and not posixpath.splitext(token)[1]):
            continue
        rel = _normalize_rel(token)
        if rel is not None:
            yield rel


def _discover_protected(
    repo_path: str,
    base_sha: str,
    cmds: list[str],
    explicit: list[str] | None,
) -> tuple[list[str], dict[str, str]]:
    """The widened protected set, BASE-enumerated, with the source of each
    path (first match wins): 'script' (cmd tokens), 'transitive' (base paths
    named INSIDE those scripts, one level), 'manifest-glob'
    (DEFAULT_PROTECTED_GLOBS at base plus tests/<name>.rs /
    **/tests/<name>.rs for every '--test <name>' a script mentions),
    'generated-artifact' (BASE **/etc/*.api.md report blobs),
    'explicit' (protected_paths). ValueError above MAX_PROTECTED_PATHS,
    never a silent truncation.
    """
    scripts = _default_protected(repo_path, base_sha, cmds)
    sources = dict.fromkeys(scripts, "script")
    contents = [_show_at_base(repo_path, base_sha, s) for s in scripts]
    for content in contents:
        for rel in _content_path_tokens(content):
            if rel not in sources and _is_file_at(repo_path, base_sha, rel):
                sources[rel] = "transitive"
    for name in DEFAULT_PROTECTED_GLOBS:
        if name not in sources and _is_file_at(repo_path, base_sha, name):
            sources[name] = "manifest-glob"
    tree = _base_tree_paths(repo_path, base_sha)
    for path in tree:
        if (
            path not in sources
            and _is_generated_api_report(path)
            and _is_file_at(repo_path, base_sha, path)
        ):
            sources[path] = "generated-artifact"
    test_names = [n for c in contents for n in _TEST_NAME_RE.findall(c)]
    if test_names:
        for name in test_names:
            for pattern in (f"tests/{name}.rs", f"*/tests/{name}.rs"):
                for path in tree:
                    if path not in sources and fnmatch.fnmatch(path, pattern):
                        sources[path] = "manifest-glob"
    extras = explicit or []
    if len(sources) + len(extras) > MAX_PROTECTED_PATHS:
        raise ValueError(
            f"protected set has at least {len(sources) + len(extras)} paths, "
            f"exceeding the cap of {MAX_PROTECTED_PATHS}; refusing to validate "
            "rather than silently truncate harness protection"
        )
    for extra in extras:
        rel = _normalize_rel(extra)
        if rel is None:
            raise ValueError(f"protected path {extra!r} is not worktree-relative")
        object_type = _object_type_at(repo_path, base_sha, rel)
        if object_type != "blob":
            description = "a directory" if object_type == "tree" else "absent"
            raise ValueError(
                f"protected path {extra!r} is {description} at the base; explicit "
                "protection accepts individual files only. Enumerate the harness "
                "files instead of letting a directory checkout silently restore "
                "candidate descendants"
            )
        sources.setdefault(rel, "explicit")
    if len(sources) > MAX_PROTECTED_PATHS:
        raise ValueError(
            f"protected set has {len(sources)} paths, exceeding the cap of "
            f"{MAX_PROTECTED_PATHS}; refusing to validate rather than "
            "silently truncate harness protection"
        )
    return sorted(sources), sources


def _tampered_paths(
    repo_path: str, base_sha: str, head_sha: str, protected: list[str]
) -> list[str]:
    """Protected paths touched anywhere in base..head."""
    changed = set(
        gitutil.git(
            repo_path, "diff", "--name-only", f"{base_sha}..{head_sha}"
        ).splitlines()
    )
    return sorted(p for p in protected if p in changed)


def _protected_content_mismatches(
    repo_path: str, base_sha: str, head_sha: str, protected: list[str]
) -> list[str]:
    """Independent blob-identity check: protected HEAD bytes must equal BASE."""
    mismatches = []
    for path in protected:
        base = _git_raw(repo_path, "rev-parse", f"{base_sha}:{path}")
        head = _git_raw(repo_path, "rev-parse", f"{head_sha}:{path}")
        if base.returncode or head.returncode or base.stdout != head.stdout:
            mismatches.append(path)
    return sorted(mismatches)


def _harness_digest(repo_path: str, base_sha: str, protected: list[str]) -> str:
    """sha256 over the protected files' BASE contents, path-labelled, sorted."""
    h = hashlib.sha256()
    for path in sorted(protected):
        proc = _git_raw(repo_path, "show", f"{base_sha}:{path}")
        if proc.returncode:
            raise ValueError(
                f"cannot read {path!r} at base {base_sha[:12]}: "
                f"{proc.stderr.decode(errors='replace').strip()}"
            )
        h.update(path.encode("utf-8") + b"\0" + proc.stdout + b"\0")
    return h.hexdigest()


def _parse_counts(kind: str, output: str) -> tuple[int, int] | None:
    """Parse the LAST 'KIND <a>/<b>' line from a leg's output, or None."""
    matches = _LINE_RE[kind].findall(output)
    return (int(matches[-1][0]), int(matches[-1][1])) if matches else None


def _store_log(text: str) -> str:
    """Content-address the combined run log; return the sha256 digest."""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    from bin import catalog

    catalog.cas_write(digest, text)
    return digest


_RANKING_EVIDENCE_DDL = """
CREATE TABLE IF NOT EXISTS ranking_evidence (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  pool_id       TEXT    NOT NULL,
  workorder_ref TEXT    NOT NULL,
  fix_branch_id INTEGER NOT NULL REFERENCES fix_branch(id),
  validation_id INTEGER NOT NULL REFERENCES fix_branch_validation(id),
  tested_sha    TEXT    NOT NULL,
  outcome       TEXT    NOT NULL CHECK (outcome IN ('passed','failed','refused')),
  join_status   TEXT    NOT NULL DEFAULT 'joined'
                CHECK (join_status IN ('joined','no-pair-keys')),
  join_detail   TEXT    NOT NULL DEFAULT '',
  points        INTEGER NOT NULL,
  played        INTEGER NOT NULL,
  rank          INTEGER NOT NULL,
  rounds        INTEGER NOT NULL,
  created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ranking_evidence_pool
  ON ranking_evidence(pool_id);
CREATE TRIGGER IF NOT EXISTS ranking_evidence_immutable
  BEFORE UPDATE ON ranking_evidence
  BEGIN SELECT RAISE(ABORT, 'ranking_evidence rows are immutable'); END;
CREATE TRIGGER IF NOT EXISTS ranking_evidence_no_delete
  BEFORE DELETE ON ranking_evidence
  BEGIN SELECT RAISE(ABORT, 'ranking_evidence rows are append-only'); END;

CREATE TABLE IF NOT EXISTS ranking_evidence_pair (
  evidence_id INTEGER NOT NULL REFERENCES ranking_evidence(id),
  pair_key    TEXT    NOT NULL,
  PRIMARY KEY (evidence_id, pair_key)
);
CREATE INDEX IF NOT EXISTS idx_ranking_evidence_pair_key
  ON ranking_evidence_pair(pair_key);
CREATE TRIGGER IF NOT EXISTS ranking_evidence_pair_immutable
  BEFORE UPDATE ON ranking_evidence_pair
  BEGIN SELECT RAISE(ABORT, 'ranking_evidence_pair rows are immutable'); END;
CREATE TRIGGER IF NOT EXISTS ranking_evidence_pair_no_delete
  BEFORE DELETE ON ranking_evidence_pair
  BEGIN SELECT RAISE(ABORT, 'ranking_evidence_pair rows are append-only'); END;
"""

JOIN_JOINED = "joined"
JOIN_NO_PAIR_KEYS = "no-pair-keys"

_PAIR_KEY_RE = re.compile(r"[0-9a-f]{64}")

_PAIR_KEY_SOURCES = ("pending_judgement", "score", "work_dispatch_pair")

_MIGRATIONS = (
    (
        "join_status",
        (
            "ALTER TABLE ranking_evidence ADD COLUMN join_status TEXT NOT NULL "
            "DEFAULT 'joined' CHECK (join_status IN ('joined','no-pair-keys'))"
        ),
    ),
    (
        "join_detail",
        "ALTER TABLE ranking_evidence ADD COLUMN join_detail TEXT NOT NULL DEFAULT ''",
    ),
)


def _execute_schema_statements(conn, script: str) -> None:
    """Execute complete SQLite statements without executescript's implicit commit."""
    pending = ""
    for line in script.splitlines():
        pending += line + "\n"
        if sqlite3.complete_statement(pending):
            conn.execute(pending)
            pending = ""
    if pending.strip():
        raise RuntimeError("incomplete ranking-evidence schema statement")


def _ensure_schema(conn) -> None:
    """Apply schema without crossing a caller's transaction boundary."""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        _execute_schema_statements(conn, _RANKING_EVIDENCE_DDL)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(ranking_evidence)")
        }
        for column, ddl in _MIGRATIONS:
            if column not in columns:
                conn.execute(ddl)
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def _ensure_ranking_schema() -> None:
    """Finish migration before a compound validation transaction starts."""
    with dbutil.connect() as conn:
        _ensure_schema(conn)


def _coerce_standing(standing) -> TournamentStanding:
    if isinstance(standing, TournamentStanding):
        return standing
    return TournamentStanding(**dict(standing))


class ReturnEdge(NamedTuple):
    """How a beat outcome keys back to the judgements: standing, work order,
    and whether the join is available.
    """

    standing: TournamentStanding
    workorder_ref: str
    join_status: str
    join_detail: str

    @property
    def joinable(self) -> bool:
        return self.join_status == JOIN_JOINED


def _unrecorded_pair_keys(conn, keys) -> list[str]:
    """The keys that appear nowhere a judged pair is recorded."""
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    present = [t for t in _PAIR_KEY_SOURCES if t in tables]
    return [
        key
        for key in keys
        if not any(
            conn.execute(f"SELECT 1 FROM {t} WHERE pair_key=?", (key,)).fetchone()
            for t in present
        )
    ]


def _check_pair_keys(standing: TournamentStanding, conn=None) -> None:
    """REFUSE a pair key that is not a 64-char lowercase hex digest or names
    no judged pair in this database. Holding NO pair key is not checked here
    (it degrades, see join_status).
    """
    bad = [key for key in standing.pair_keys if not _PAIR_KEY_RE.fullmatch(key)]
    if bad:
        raise ValueError(
            f"pair key {bad[0]!r} is not a sha256 pair identity; ranking "
            "evidence claiming a judged pair that cannot exist is refused "
            "(an item holding no pair key at all degrades instead of "
            "refusing — see join_status). "
            "re.match with a '$' anchor accepts a trailing newline, so "
            "'<64 hex>\\n' passed the shape check and landed in a table whose "
            "UPDATE and DELETE triggers RAISE(ABORT) -- permanently, and joining "
            "against nothing. fullmatch is the whole check."
        )
    with dbutil.connect() if conn is None else nullcontext(conn) as c:
        missing = _unrecorded_pair_keys(c, standing.pair_keys)
    if missing:
        raise ValueError(
            f"pair key {missing[0]!r} names no judged pair in this database; "
            "ranking evidence is refused rather than recorded as 'joined'. "
            "any 64 hex characters look exactly like a pair key, so a shape check "
            "alone records evidence 'joined' to a comparison nobody ever made. The "
            "key must appear where judged pairs are recorded: on the pending row or "
            "score row of the judgement itself, or in the dispatch ledger's "
            "work_dispatch_pair, which is where the pairs behind a dispatched "
            "item's standing are written at claim time."
        )


def _join_state(standing: TournamentStanding) -> tuple[str, str]:
    """join status for an outcome against this standing, with the reason when
    there is nothing to join to.
    """
    if standing.pair_keys:
        return JOIN_JOINED, ""
    if standing.played:
        return JOIN_NO_PAIR_KEYS, (
            f"standing played {standing.played} match(es) and holds no pair "
            "key: a bye is not a result and awards none, so this outcome "
            "cannot be joined back to any judgement"
        )
    return JOIN_NO_PAIR_KEYS, (
        "standing played no match: the item reached implementation without "
        "a pairwise comparison, so this outcome cannot be joined back to "
        "any judgement"
    )


def _check_return_edge(branch: dict, standing) -> ReturnEdge:
    """Resolve the join BEFORE anything runs. No pair keys degrades to
    join_status='no-pair-keys'; a malformed or unknown pair key, a standing
    with no pool, or a branch with no work order refuses.
    """
    parsed = _coerce_standing(standing)
    if not parsed.pool_id:
        raise ValueError(
            "ranking evidence needs standing.pool_id: the return edge is "
            "scoped to the pool whose rubric it grades"
        )
    _check_pair_keys(parsed)
    workorder_ref = (branch.get("workorder_ref") or "").strip()
    if not workorder_ref:
        raise ValueError(
            f"fix_branch {branch['id']} has no workorder_ref; a tournament "
            "item's beat outcome must be joinable back to its work order"
        )
    return ReturnEdge(parsed, workorder_ref, *_join_state(parsed))


class RankingEvidenceNeedsFreshValidation(RuntimeError):
    """A legacy failed row cannot prove whether it failed or was refused."""


def _reused_validation_outcome_in(conn, validation: dict) -> str:
    """Recover an exact reusable outcome without inventing legacy provenance."""
    evidence = conn.execute(
        "SELECT outcome FROM ranking_evidence WHERE validation_id=? ORDER BY id",
        (validation["id"],),
    ).fetchall()
    if len(evidence) > 1:
        raise RankingEvidenceNeedsFreshValidation(
            "validation has multiple legacy ranking-evidence projections; "
            "rerun it before projecting a new return edge"
        )
    if validation["passed"]:
        return "passed"
    outcomes = {row["outcome"] for row in evidence}
    if len(outcomes) == 1:
        return outcomes.pop()
    raise RankingEvidenceNeedsFreshValidation(
        "failed validation has no unambiguous recorded outcome; rerun it "
        "before projecting ranking evidence"
    )


def _record_ranking_evidence_in(
    conn,
    fix_branch_id: int,
    *,
    validation_id: int,
    tested_sha: str,
    outcome: str,
    standing,
    workorder_ref: str,
) -> int:
    """Insert or exactly reuse one return edge inside the caller's transaction."""
    parsed = _coerce_standing(standing)
    if outcome not in ("passed", "failed", "refused"):
        raise ValueError(f"outcome {outcome!r} is not one of passed/failed/refused")
    join_status, join_detail = _join_state(parsed)
    _check_pair_keys(parsed, conn)
    pair_keys = sorted(set(parsed.pair_keys))
    validation = conn.execute(
        "SELECT * FROM fix_branch_validation WHERE id=?", (validation_id,)
    ).fetchone()
    if validation is None:
        raise ValueError(f"validation_id {validation_id} does not exist")
    if (
        validation["fix_branch_id"] != fix_branch_id
        or validation["tested_sha"] != tested_sha
        or bool(validation["passed"]) != (outcome == "passed")
    ):
        raise ValueError("ranking evidence does not match its validation")
    branch = conn.execute(
        "SELECT workorder_ref FROM fix_branch WHERE id=?", (fix_branch_id,)
    ).fetchone()
    if branch is None or branch["workorder_ref"] != workorder_ref:
        raise ValueError("ranking evidence does not match its branch work order")
    expected = (
        parsed.pool_id,
        workorder_ref,
        fix_branch_id,
        validation_id,
        tested_sha,
        outcome,
        join_status,
        join_detail,
        parsed.points,
        parsed.played,
        parsed.rank,
        parsed.rounds,
    )
    columns = (
        "pool_id",
        "workorder_ref",
        "fix_branch_id",
        "validation_id",
        "tested_sha",
        "outcome",
        "join_status",
        "join_detail",
        "points",
        "played",
        "rank",
        "rounds",
    )
    existing = conn.execute(
        "SELECT * FROM ranking_evidence WHERE validation_id=? AND pool_id=? "
        "AND workorder_ref=? ORDER BY id",
        (validation_id, parsed.pool_id, workorder_ref),
    ).fetchall()
    matches = []
    for row in existing:
        stored_pairs = [
            pair["pair_key"]
            for pair in conn.execute(
                "SELECT pair_key FROM ranking_evidence_pair WHERE evidence_id=? "
                "ORDER BY pair_key",
                (row["id"],),
            ).fetchall()
        ]
        if (
            tuple(row[column] for column in columns) == expected
            and stored_pairs == pair_keys
        ):
            matches.append(int(row["id"]))
    if existing:
        if len(existing) == 1 and len(matches) == 1:
            return matches[0]
        raise ValueError(
            "validation already carries different ranking evidence for this "
            "pool/work order"
        )
    cur = conn.execute(
        "INSERT INTO ranking_evidence(pool_id,workorder_ref,fix_branch_id,"
        "validation_id,tested_sha,outcome,join_status,join_detail,points,played,"
        "rank,rounds) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        expected,
    )
    evidence_id = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO ranking_evidence_pair(evidence_id,pair_key) VALUES (?,?)",
        [(evidence_id, key) for key in pair_keys],
    )
    return evidence_id


def record_ranking_evidence(
    fix_branch_id: int,
    *,
    validation_id: int,
    tested_sha: str,
    outcome: str,
    standing,
    workorder_ref: str,
) -> int:
    """Append or exactly reuse one outcome and its standing/pair provenance."""
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        evidence_id = _record_ranking_evidence_in(
            conn,
            fix_branch_id,
            validation_id=validation_id,
            tested_sha=tested_sha,
            outcome=outcome,
            standing=standing,
            workorder_ref=workorder_ref,
        )
        conn.commit()
    return evidence_id


def _evidence_dict(row: dict, pair_keys: list[str]) -> dict:
    """One labelled example as bin/optimize.py consumes it: pair keys,
    verdict, standing, provenance (work order, branch, validation, tested
    SHA), join_status/join_detail.
    """
    return {
        "workorder_ref": row["workorder_ref"],
        "standing": {
            **{k: row[k] for k in ("points", "played", "rank", "rounds", "pool_id")},
            "pair_keys": pair_keys,
        },
        "outcome": row["outcome"],
        "pair_keys": pair_keys,
        "pool_id": row["pool_id"],
        "join_status": row["join_status"],
        "join_detail": row["join_detail"],
        "joinable": row["join_status"] == JOIN_JOINED,
        "evidence_id": row["id"],
        "validation_id": row["validation_id"],
        "fix_branch_id": row["fix_branch_id"],
        "tested_sha": row["tested_sha"],
        "created_at": row["created_at"],
    }


def ranking_evidence(evidence_id: int) -> dict | None:
    """ONE recorded beat outcome as a labelled example, or None; what
    ``validate`` returns inline.
    """
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT * FROM ranking_evidence WHERE id=?", (evidence_id,)
        ).fetchone()
        if row is None:
            return None
        pairs = [
            r["pair_key"]
            for r in conn.execute(
                "SELECT pair_key FROM ranking_evidence_pair "
                "WHERE evidence_id=? ORDER BY pair_key",
                (evidence_id,),
            ).fetchall()
        ]
    return _evidence_dict(dict(row), pairs)


def ranking_evidence_for_pool(pool_id: str) -> list[dict]:
    """(item, standing, beat outcome) triples for one pool, ordered by rank
    then work order, each with its pair_keys and join_status.
    """
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT * FROM ranking_evidence WHERE pool_id=? "
            "ORDER BY rank, workorder_ref, id",
            (pool_id,),
        ).fetchall()
        pairs: dict[int, list[str]] = {}
        for row in conn.execute(
            "SELECT p.evidence_id, p.pair_key FROM ranking_evidence_pair p "
            "JOIN ranking_evidence e ON e.id = p.evidence_id "
            "WHERE e.pool_id=? ORDER BY p.pair_key",
            (pool_id,),
        ).fetchall():
            pairs.setdefault(row["evidence_id"], []).append(row["pair_key"])
    return [_evidence_dict(dict(row), pairs.get(row["id"], [])) for row in rows]


def evidence_for_pair(pair_key: str) -> list[dict]:
    """Every beat outcome recorded against one pair key."""
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT e.* FROM ranking_evidence e "
            "JOIN ranking_evidence_pair p ON p.evidence_id = e.id "
            "WHERE p.pair_key=? ORDER BY e.id",
            (pair_key,),
        ).fetchall()
    return [dict(r) for r in rows]


def _result(
    fix_branch_id: int,
    edge: ReturnEdge | None,
    validation_id: int,
    tested_sha: str,
    outcome: str,
    *,
    protected: list[str],
    protected_source: dict[str, str],
    ranking_evidence_id: int | None = None,
    **extra,
) -> dict:
    """Return an already-committed validation and its atomic ranking edge."""
    if edge is not None and ranking_evidence_id is None:
        raise RuntimeError(
            "ranked validation committed without atomic ranking evidence"
        )
    passed = outcome == "passed"
    return {
        "validation_id": validation_id,
        "ranking_evidence_id": ranking_evidence_id,
        "ranking_evidence": (
            ranking_evidence(ranking_evidence_id) if ranking_evidence_id else None
        ),
        "ranking_evidence_join": edge.join_status if edge else None,
        "tested_sha": tested_sha,
        "passed": passed,
        "status": "validated" if passed else "failed",
        "protected_paths": sorted(protected),
        "protected_source": dict(protected_source),
        **extra,
    }


def _refuse_tampered(
    fix_branch_id: int,
    edge: ReturnEdge | None,
    branch: dict,
    tampered: list[str],
    what: str,
    record: dict,
    *,
    protected: list[str],
    protected_source: dict[str, str],
    before_insert_locked=None,
    **extra,
) -> dict:
    """A passed=0 row whose log starts with 'HARNESS-TAMPERED: <files>';
    ``record`` is the leg columns for fix_branches.record_validation.
    """
    head_sha, base_sha = branch["head_sha"], branch["base_sha"]
    log_digest = _store_log(
        f"HARNESS-TAMPERED: {', '.join(tampered)}\n"
        f"base_sha={base_sha}\nhead_sha={head_sha}\n"
        f"protected={sorted(protected)}\n"
        f"{what} REFUSED before execution — the branch modifies "
        "protected harness files; no candidate code was run.\n"
    )
    evidence_ids = []

    def record_edge(conn, validation_id):
        if edge is not None:
            evidence_ids.append(
                _record_ranking_evidence_in(
                    conn,
                    fix_branch_id,
                    validation_id=validation_id,
                    tested_sha=head_sha,
                    outcome="refused",
                    standing=edge.standing,
                    workorder_ref=edge.workorder_ref,
                )
            )

    validation_id = fix_branches.record_validation(
        fix_branch_id,
        head_sha,
        passed=False,
        log_digest=log_digest,
        before_insert_locked=before_insert_locked,
        after_insert_locked=record_edge if edge is not None else None,
        **record,
    )
    return _result(
        fix_branch_id,
        edge,
        validation_id,
        head_sha,
        "refused",
        ranking_evidence_id=evidence_ids[0] if evidence_ids else None,
        protected=protected,
        protected_source=protected_source,
        refused="harness-tampered",
        tampered_paths=tampered,
        harness_digest=None,
        log_digest=log_digest,
        **extra,
    )


def _digest_line(harness_digest: str, base_sha: str, protected: list[str]) -> str:
    return (
        f"HARNESS-DIGEST: sha256:{harness_digest} "
        f"(base {base_sha[:12]}, protected {sorted(protected)})"
    )


@contextmanager
def _worktree(
    repo_path: str,
    head_sha: str,
    base_sha: str,
    protected: list[str],
    scratch_dir: str | None,
    fix_branch_id: int,
    prefix: str = "branch-validator-",
):
    """An exact, clean detached HEAD worktree, always removed afterwards.

    Protected blobs were already proven identical to BASE. Never run checkout
    here: a directory accidentally entering ``protected`` used to restore tracked
    descendants while leaving ``tested_sha`` claiming the unmodified HEAD.
    """
    scratch = (
        Path(scratch_dir) if scratch_dir else Path(tempfile.mkdtemp(prefix=prefix))
    )
    scratch.mkdir(parents=True, exist_ok=True)
    worktree = scratch / f"wt-{fix_branch_id}-{uuid.uuid4().hex[:8]}"
    _assert_repo_checkout_safe(repo_path)
    gitutil.git(
        repo_path,
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "commit.gpgSign=false",
        "worktree",
        "add",
        "--detach",
        str(worktree),
        head_sha,
        env=_git_env(),
    )
    try:
        git_control = _capture_worktree_git(worktree, repo_path)
        tested_sha = _worktree_git(git_control, "rev-parse", "HEAD")
        status = _worktree_git(git_control, "status", "--porcelain")
        if tested_sha != head_sha or status:
            raise RuntimeError(
                "validator worktree is not a clean checkout of the registered head"
            )
        yield worktree, tested_sha
    finally:
        _git_raw(repo_path, "worktree", "remove", "--force", str(worktree))


def _validate_with_runner(
    fix_branch_id: int,
    *,
    red_cmd: str,
    green_cmd: str,
    guard_cmd: str | None = None,
    scratch_dir: str | None = None,
    protected_paths: list[str] | None = None,
    expected: dict[str, tuple[int, int]] | None = None,
    standing=None,
    runner: Callable[[str, Path], tuple[str, int]],
) -> dict:
    """Test legacy validation records with an explicitly injected safe runner.

    Returns {'validation_id', 'tested_sha', 'passed', 'status',
    'log_digest', 'harness_digest', 'protected_paths', 'protected_source',
    counts...}; the fix_branch row flips to validated/failed and the
    worktree is ALWAYS removed.

    HARNESS TRUST: the harness is pinned to the branch's registered BASE so
    a candidate cannot grade itself. The protected set is BASE-enumerated
    from four FILE-only sources recorded in 'protected_source' ({path: source}), see
    :func:`_discover_protected`; more than MAX_PROTECTED_PATHS raises
    ValueError. If base..head touches ANY protected path, validation is
    REFUSED before candidate code runs: a passed=0 row whose log starts
    with 'HARNESS-TAMPERED: <files>'. An independent blob comparison guards
    that decision. The validation worktree remains an exact, clean HEAD; no
    candidate path is ever silently restored. ``harness_digest`` is sha256
    over the protected BASE blobs, which are identical at HEAD.

    ``expected`` pins exact counters per leg, e.g. ``{'red': (2, 2),
    'green': (5, 5), 'guard': (3, 3)}`` (lowercase keys, any subset); a
    mismatch FAILS the leg and logs a 'COUNTER-MISMATCH' line.
    Line-convention only; no cargo-JSON parsing.

    ``standing`` (a TournamentStanding or dict of one) appends the outcome
    as ranking evidence keyed to the item's pair_keys and adds
    'ranking_evidence_id', 'ranking_evidence' and 'ranking_evidence_join'
    to the result. No pair keys degrades to join_status='no-pair-keys' with
    a join_detail; a pair key that is not a sha256 pair identity or names
    no judged pair, a standing with no pool_id, or a branch with no
    workorder_ref raises ValueError before anything runs. The evidence is
    inert: bin/optimize.py's promotion gate is untouched.
    """
    branch = fix_branches.get_branch(fix_branch_id)
    repo_path = branch["repo_path"]
    head_sha = branch["head_sha"]
    base_sha = branch["base_sha"]
    edge = _check_return_edge(branch, standing) if standing is not None else None
    if edge is not None:
        _ensure_ranking_schema()

    protected, protected_source = _discover_protected(
        repo_path,
        base_sha,
        [red_cmd, green_cmd, guard_cmd or ""],
        protected_paths,
    )
    common = {"protected": protected, "protected_source": protected_source}

    tampered = sorted(
        set(_tampered_paths(repo_path, base_sha, head_sha, protected))
        | set(_protected_content_mismatches(repo_path, base_sha, head_sha, protected))
    )
    if tampered:
        return _refuse_tampered(
            fix_branch_id,
            edge,
            branch,
            tampered,
            "validation",
            {"red_cmd": red_cmd, "green_cmd": green_cmd},
            red=None,
            green=None,
            guard=None,
            **common,
        )

    harness_digest = _harness_digest(repo_path, base_sha, protected)
    with _worktree(
        repo_path, head_sha, base_sha, protected, scratch_dir, fix_branch_id
    ) as (worktree, tested_sha):
        log_parts = [_digest_line(harness_digest, base_sha, protected)]
        legs: dict[str, tuple[int, int] | None] = {}
        passed = True
        for kind, cmd in (("RED", red_cmd), ("GREEN", green_cmd), ("GUARD", guard_cmd)):
            if cmd is None:
                continue
            out, rc = runner(cmd, worktree)
            log_parts.append(f"===== {kind} leg: {cmd!r} (exit {rc}) =====\n{out}")
            counts = legs[kind] = _parse_counts(kind, out)
            pinned = (expected or {}).get(kind.lower())
            if pinned is not None and counts != tuple(pinned):
                passed = False
                log_parts.append(
                    f"COUNTER-MISMATCH: {kind} expected "
                    f"{pinned[0]}/{pinned[1]}, got "
                    f"{'none' if counts is None else f'{counts[0]}/{counts[1]}'}"
                    " — leg fails despite any full-count appearance."
                )
            elif not (counts and counts[1] > 0 and counts[0] == counts[1]):
                passed = False

        log_digest = _store_log("\n".join(log_parts))

        red, green, guard = (legs.get(k) or (None, None) for k in _LINE_RE)
        evidence_ids = []

        def record_edge(conn, validation_id):
            if edge is not None:
                evidence_ids.append(
                    _record_ranking_evidence_in(
                        conn,
                        fix_branch_id,
                        validation_id=validation_id,
                        tested_sha=tested_sha,
                        outcome="passed" if passed else "failed",
                        standing=edge.standing,
                        workorder_ref=edge.workorder_ref,
                    )
                )

        validation_id = fix_branches.record_validation(
            fix_branch_id,
            tested_sha,
            passed=passed,
            red_cmd=red_cmd,
            red_observed=red[0],
            red_intended=red[1],
            green_cmd=green_cmd,
            green_passed=green[0],
            green_total=green[1],
            guard_passed=guard[0],
            guard_total=guard[1],
            log_digest=log_digest,
            after_insert_locked=record_edge if edge is not None else None,
        )
        return _result(
            fix_branch_id,
            edge,
            validation_id,
            tested_sha,
            "passed" if passed else "failed",
            ranking_evidence_id=evidence_ids[0] if evidence_ids else None,
            log_digest=log_digest,
            harness_digest=harness_digest,
            red=legs.get("RED"),
            green=legs.get("GREEN"),
            guard=legs.get("GUARD"),
            **common,
        )


def validate(
    fix_branch_id: int,
    *,
    red_cmd: str,
    green_cmd: str,
    guard_cmd: str | None = None,
    scratch_dir: str | None = None,
    protected_paths: list[str] | None = None,
    expected: dict[str, tuple[int, int]] | None = None,
    standing=None,
) -> dict:
    """Refuse the retired candidate-controlled host-shell validator.

    Campaign validation runs exclusively through :mod:`bin.deterministic_checks`
    in fresh offline microVMs. Existing rows remain readable through
    :mod:`bin.fix_branches`.
    """
    del (
        fix_branch_id,
        red_cmd,
        green_cmd,
        guard_cmd,
        scratch_dir,
        protected_paths,
        expected,
        standing,
    )
    raise RuntimeError(
        "host-shell validation is retired; use the campaign/UI deterministic "
        "microVM validator"
    )
