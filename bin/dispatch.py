#!/usr/bin/env python3
"""Settled tournament position -> implementation queue: the join between
``swiss.standings`` and ``branch_author``, the only place an item stops being
a judged artifact and becomes work.

Ordering is ``swiss.standings`` (pairwise points, best first;
docs/design/priority-tournament.md), never ``WorkOrderDraft.priority``, which
rides along in the payload for later comparison only. Only items with a
settled position are dispatched: the guard counts decided matches (wins +
draws + losses), not ``played``, so an unplayed item is skipped rather than
queued last. A discarded item is absent from standings; the pool is re-read
inside the claim transaction because a run spends minutes per item and the
judge queue keeps moving.

Idempotence: the claim key is sha256 over the item's pool content (the pair
key's identity applied to one side). A ``work_dispatch`` row is written at
``claimed`` BEFORE the backend runs, under a partial UNIQUE index on (domain,
dispatch key), carrying the deterministic branch name, pool id and pair keys;
it then moves to exactly one terminal outcome. A kill in between leaves a row
NAMING the branch, and the retry reports ``already-dispatched`` with the
unresolved claim in its detail; only the unattended campaign worker, under an
exclusive per-domain recovery lease, may re-adopt that exact row. A
``failed`` row does not claim the key (nothing was authored) and never blocks
the rest of the table.

Return edge: :func:`standing_for_branch` rebuilds the standing from
``work_dispatch``/``work_dispatch_pair`` so the campaign microVM validator
can record the beat outcome as ranking evidence.

Routing is fail-CLOSED (unlike ``branch_author.is_authorable(None)``): an
``investigation``, an unknown type, and a missing work type all route to
``human-queue`` and land in the ``work_type_refusal`` ledger, because an
investigation handed to a backend produces an empty commit.
"""

from __future__ import annotations

import fcntl
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, swiss
from bin.branch_author import (
    AUTHORABLE_WORK_TYPES,
    AuthoringError,
    NotAuthorable,
    WorkOrderRefused,
)
from bin.cliutil import subcommands
from bin.workorder import TournamentStanding, canonical_workorder_files

DEST_BRANCH_AUTHOR = "branch-author"
DEST_HUMAN_QUEUE = "human-queue"
DESTINATIONS = (DEST_BRANCH_AUTHOR, DEST_HUMAN_QUEUE)

OUTCOME_CLAIMED = "claimed"
OUTCOME_AUTHORED = "authored"
OUTCOME_ROUTED_TO_HUMAN = "routed-to-human"
OUTCOME_FAILED = "failed"
OUTCOME_ALREADY_DISPATCHED = "already-dispatched"
OUTCOME_DISCARDED_SINCE_QUEUED = "discarded-since-queued"

TERMINAL_OUTCOMES = (OUTCOME_AUTHORED, OUTCOME_ROUTED_TO_HUMAN, OUTCOME_FAILED)
PERSISTED_OUTCOMES = (OUTCOME_CLAIMED,) + TERMINAL_OUTCOMES
REPORT_ONLY_OUTCOMES = (OUTCOME_ALREADY_DISPATCHED, OUTCOME_DISCARDED_SINCE_QUEUED)

assert set(PERSISTED_OUTCOMES).isdisjoint(REPORT_ONLY_OUTCOMES), (
    "a report-only outcome describes an item this run did NOT take off the "
    "queue, so it can never be a row's state: already-dispatched names "
    "somebody else's row and discarded-since-queued names no row at all"
)

MIN_PLAYED_FOR_A_POSITION = 1

DEFAULT_BRANCH_PREFIX = "dispatch"


_WORK_DISPATCH_DDL = """
CREATE TABLE IF NOT EXISTS work_dispatch (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  domain_id      INTEGER NOT NULL,
  dispatch_key   TEXT NOT NULL,
  item_id        TEXT NOT NULL DEFAULT '',
  pool_id        TEXT NOT NULL DEFAULT '',
  standing_rank  INTEGER NOT NULL DEFAULT 0,
  points         INTEGER NOT NULL DEFAULT 0,
  played         INTEGER NOT NULL DEFAULT 0,
  rounds         INTEGER NOT NULL DEFAULT 0,
  work_type      TEXT NOT NULL DEFAULT '',
  destination    TEXT NOT NULL
                 CHECK (destination IN ('branch-author', 'human-queue')),
  outcome        TEXT NOT NULL
                 CHECK (outcome IN ('claimed', 'authored', 'routed-to-human',
                                    'failed')),
  workorder_ref  TEXT NOT NULL DEFAULT '',
  branch_name    TEXT NOT NULL DEFAULT '',
  fix_branch_id  INTEGER,
  authoring_id   INTEGER,
  refusal_id     INTEGER,
  detail         TEXT NOT NULL DEFAULT '',
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_dispatch_claim
  ON work_dispatch(domain_id, dispatch_key) WHERE outcome <> 'failed';
CREATE INDEX IF NOT EXISTS idx_work_dispatch_domain
  ON work_dispatch(domain_id, id);
DROP TRIGGER IF EXISTS work_dispatch_immutable;
CREATE TRIGGER IF NOT EXISTS work_dispatch_only_a_claim_resolves_once
  BEFORE UPDATE ON work_dispatch
  WHEN OLD.outcome <> 'claimed'
    OR NEW.outcome = 'claimed'
    OR NEW.domain_id <> OLD.domain_id
    OR NEW.dispatch_key <> OLD.dispatch_key
    OR NEW.item_id <> OLD.item_id
    OR NEW.pool_id <> OLD.pool_id
    OR NEW.workorder_ref <> OLD.workorder_ref
    OR NEW.standing_rank <> OLD.standing_rank
    OR NEW.points <> OLD.points
    OR NEW.played <> OLD.played
    OR NEW.rounds <> OLD.rounds
    OR NEW.work_type <> OLD.work_type
    OR NEW.destination <> OLD.destination
    OR NEW.branch_name <> OLD.branch_name
    OR NEW.created_at <> OLD.created_at
  BEGIN
    SELECT RAISE(ABORT, 'a work_dispatch row moves from its claim to ONE terminal outcome and nowhere else; the claimed standing is immutable');
  END;
CREATE TRIGGER IF NOT EXISTS work_dispatch_no_delete
  BEFORE DELETE ON work_dispatch
  BEGIN SELECT RAISE(ABORT, 'work_dispatch rows are append-only'); END;

CREATE TABLE IF NOT EXISTS work_dispatch_pair (
  dispatch_id INTEGER NOT NULL REFERENCES work_dispatch(id),
  pair_key    TEXT    NOT NULL,
  PRIMARY KEY (dispatch_id, pair_key)
);
CREATE INDEX IF NOT EXISTS idx_work_dispatch_pair_key
  ON work_dispatch_pair(pair_key);
CREATE TRIGGER IF NOT EXISTS work_dispatch_pair_immutable
  BEFORE UPDATE ON work_dispatch_pair
  BEGIN SELECT RAISE(ABORT, 'work_dispatch_pair rows are immutable'); END;
CREATE TRIGGER IF NOT EXISTS work_dispatch_pair_no_delete
  BEFORE DELETE ON work_dispatch_pair
  BEGIN SELECT RAISE(ABORT, 'work_dispatch_pair rows are append-only'); END;

CREATE TABLE IF NOT EXISTS work_dispatch_recovery (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  dispatch_id INTEGER NOT NULL REFERENCES work_dispatch(id),
  source      TEXT NOT NULL CHECK (length(trim(source)) > 0),
  detail      TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_work_dispatch_recovery_dispatch
  ON work_dispatch_recovery(dispatch_id, id);
CREATE TRIGGER IF NOT EXISTS work_dispatch_recovery_immutable
  BEFORE UPDATE ON work_dispatch_recovery
  BEGIN SELECT RAISE(ABORT, 'work_dispatch recovery rows are immutable'); END;
CREATE TRIGGER IF NOT EXISTS work_dispatch_recovery_no_delete
  BEFORE DELETE ON work_dispatch_recovery
  BEGIN SELECT RAISE(ABORT, 'work_dispatch recovery rows are append-only'); END;
"""

_WORK_DISPATCH_ADDED_COLUMNS = (
    ("pool_id", "TEXT NOT NULL DEFAULT ''"),
    ("rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("author_attempt_id", "INTEGER"),
    ("author_attempt_ordinal", "INTEGER"),
    ("author_dispatch_id", "INTEGER"),
    ("author_context_digest", "TEXT"),
)


def _work_dispatch_attempt_trigger_ddl(operation: str) -> str:
    """Bind an authored outcome to the exact append-only producing attempt."""
    if operation not in ("INSERT", "UPDATE"):
        raise ValueError(f"unsupported trigger operation {operation!r}")
    suffix = operation.lower()
    return f"""
    CREATE TRIGGER IF NOT EXISTS work_dispatch_author_attempt_{suffix}
      BEFORE {operation} ON work_dispatch
      WHEN (
        NEW.outcome='authored' AND NOT EXISTS (
          SELECT 1 FROM branch_author_attempt a
          JOIN branch_author_attempt_event e
            ON e.attempt_id=a.id AND e.kind='candidate'
          JOIN branch_authoring ba
            ON ba.id=NEW.authoring_id AND ba.author_attempt_id=a.id
          JOIN domain d ON d.id=NEW.domain_id
          WHERE a.id=NEW.author_attempt_id
            AND a.ordinal=NEW.author_attempt_ordinal
            AND a.dispatch_id=NEW.id
            AND NEW.author_dispatch_id=NEW.id
            AND a.author_context_digest=NEW.author_context_digest
            AND json_extract(a.author_context,'$.WORKORDER_DISPATCH_ID')=
                CAST(NEW.id AS TEXT)
            AND json_extract(a.author_context,'$.WORKORDER_DOMAIN')=d.name
            AND json_extract(a.author_context,'$.WORKORDER_KEY')=NEW.dispatch_key
            AND json_extract(a.author_context,'$.WORKORDER_ITEM_ID')=NEW.item_id
            AND json_extract(a.author_context,'$.WORKORDER_POOL_ID')=NEW.pool_id
            AND json_extract(a.author_context,'$.WORKORDER_WORK_TYPE')=NEW.work_type
            AND json_extract(a.author_context,'$.WORKORDER_RANK')=
                CAST(NEW.standing_rank AS TEXT)
            AND json_extract(a.author_context,'$.WORKORDER_POINTS')=
                CAST(NEW.points AS TEXT)
            AND json_extract(a.author_context,'$.WORKORDER_PLAYED')=
                CAST(NEW.played AS TEXT)
            AND ba.fix_branch_id=NEW.fix_branch_id)
      ) OR (
        NEW.outcome<>'authored' AND (
          NEW.author_attempt_id IS NOT NULL OR
          NEW.author_attempt_ordinal IS NOT NULL OR
          NEW.author_dispatch_id IS NOT NULL OR
          NEW.author_context_digest IS NOT NULL)
      )
      BEGIN SELECT RAISE(ABORT,
        'work_dispatch author attempt does not match authored provenance'); END
    """


def _ensure_schema(conn) -> None:
    """Apply the ledger DDL and add the return-edge columns. Pre-migration rows
    carry pool_id '' and rounds 0; :func:`standing_for_branch` refuses them
    BY NAME rather than inventing a pool.
    """
    conn.executescript(_WORK_DISPATCH_DDL)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(work_dispatch)")}
    for column, decl in _WORK_DISPATCH_ADDED_COLUMNS:
        if column not in columns:
            conn.execute(f"ALTER TABLE work_dispatch ADD COLUMN {column} {decl}")
    for operation in ("INSERT", "UPDATE"):
        conn.execute(_work_dispatch_attempt_trigger_ddl(operation))
    conn.commit()


def init() -> None:
    """Apply the shared schema plus the work_dispatch ledger. Idempotent."""
    from bin import branch_author

    branch_author.init()
    with dbutil.connect() as conn:
        _ensure_schema(conn)


def dispatch_key(content: str) -> str:
    """sha256 over the pool content (canonical JSON of the judged payload, the
    pair key's material one side at a time); stable across re-generation.
    """
    return swiss.content_digest(content)


def work_type_of(payload: Any) -> str:
    """Declared ``WorkOrder.work_type`` of a judged payload, or '' (none
    declared, which routes to a person).
    """
    if not isinstance(payload, dict):
        return ""
    order = payload.get("work_order")
    for source in ((order if isinstance(order, dict) else {}), payload):
        declared = source.get("work_type")
        if isinstance(declared, str) and declared.strip():
            return declared.strip().lower()
    return ""


def workorder_files_of(payload: Any) -> list[str]:
    """Canonical WorkOrder.files scope (empty when the order declares none)."""
    if not isinstance(payload, dict):
        return []
    order = payload.get("work_order")
    if not isinstance(order, dict):
        return []
    return canonical_workorder_files(order.get("files", []))


def destination_for(work_type: str | None) -> str:
    """Fail-closed: only mechanically-authorable types reach a backend; ``None``
    and '' route to a person (unlike ``branch_author.is_authorable``), since
    an absent work type is a defect in the item.
    """
    return (
        DEST_BRANCH_AUTHOR if work_type in AUTHORABLE_WORK_TYPES else DEST_HUMAN_QUEUE
    )


@dataclass(frozen=True)
class QueueEntry:
    """One settled item, ready to hand off."""

    key: str
    item_id: str
    rank: int
    work_type: str
    destination: str
    title: str
    standing: TournamentStanding
    workorder_files: list[str] = field(default_factory=list)
    payload: dict = field(default_factory=dict, repr=False)

    @property
    def points(self) -> int:
        return self.standing.points

    @property
    def played(self) -> int:
        return self.standing.played

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "item_id": self.item_id,
            "rank": self.rank,
            "points": self.points,
            "played": self.played,
            "work_type": self.work_type,
            "workorder_files": list(self.workorder_files),
            "destination": self.destination,
            "title": self.title,
            "standing": self.standing.model_dump(),
        }


@dataclass(frozen=True)
class DispatchRecord:
    """What happened to one queue entry."""

    key: str
    item_id: str
    rank: int
    work_type: str
    destination: str
    outcome: str
    title: str = ""
    detail: str = ""
    branch_name: str = ""
    fix_branch_id: int | None = None
    authoring_id: int | None = None
    author_attempt_id: int | None = None
    author_attempt_ordinal: int | None = None
    author_dispatch_id: int | None = None
    author_context_digest: str | None = None
    refusal_id: int | None = None
    dispatch_id: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _title_of(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("title", "label"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    order = payload.get("work_order")
    if isinstance(order, dict) and isinstance(order.get("title"), str):
        return order["title"].strip()
    return ""


def _pair_keys_for(pool: swiss.Pool, item_id: str) -> list[str]:
    keys: list[str] = []
    for result in swiss.live_results(pool):
        if item_id in (result.item_a, result.item_b) and result.pair_key not in keys:
            keys.append(result.pair_key)
    return keys


def decided_matches(row: swiss.Standing) -> int:
    """wins + draws + losses; ``Standing.played`` also counts pairings whose
    result scores nothing.
    """
    return row.wins + row.draws + row.losses


def queue_from_pool(
    pool: swiss.Pool,
    *,
    pool_id: str = "",
    min_played: int = MIN_PLAYED_FOR_A_POSITION,
    limit: int | None = None,
) -> list[QueueEntry]:
    """Settled items of an in-memory ``swiss.Pool`` in standings order.
    ``min_played`` counts :func:`decided_matches`, never ``Standing.played``:
    swiss records no result for a skipped pairing (no played count, no rank),
    and the filter is what keeps a position nothing established out of the
    queue if the two ever stop agreeing.
    """
    if min_played < MIN_PLAYED_FOR_A_POSITION:
        raise ValueError(
            f"min_played={min_played} would dispatch items with no played "
            "match; rank 0 is not a position, it is the absence of one"
        )
    rounds = swiss.rounds_total(pool)
    entries: list[QueueEntry] = []
    for row in swiss.standings(pool):
        if row.item_id in pool.discarded:
            continue
        if decided_matches(row) < min_played or row.rank < 1:
            continue
        item = pool.items[row.item_id]
        payload = item.payload if isinstance(item.payload, dict) else {}
        work_type = work_type_of(payload)
        entries.append(
            QueueEntry(
                key=dispatch_key(item.content),
                item_id=row.item_id,
                rank=row.rank,
                work_type=work_type,
                destination=destination_for(work_type),
                title=_title_of(payload),
                workorder_files=workorder_files_of(payload),
                standing=TournamentStanding(
                    points=row.points,
                    played=row.played,
                    rank=row.rank,
                    rounds=rounds,
                    pool_id=pool_id,
                    pair_keys=_pair_keys_for(pool, row.item_id),
                ),
                payload=payload,
            )
        )
        if limit is not None and len(entries) >= limit:
            break
    return entries


def _resolve_domain(domain) -> tuple[int, str]:
    by_id = isinstance(domain, int) or (isinstance(domain, str) and domain.isdigit())
    with dbutil.connect() as conn:
        row = conn.execute(
            f"SELECT id, name FROM domain WHERE {'id' if by_id else 'name'}=?",
            (int(domain) if by_id else str(domain),),
        ).fetchone()
    if row is None:
        raise LookupError(f"no domain {domain!r} in {dbutil.db_path()}")
    return int(row["id"]), str(row["name"])


def _config_for(conn, domain_id: int, rubric: str | None):
    """The human job configuration to read the pool through. Unlike
    ``bin.generate_cards`` (arbitrary active human config fallback), an
    explicit --rubric matching nothing raises: dispatch authors REAL
    branches.
    """
    from bin import generate_cards

    cfg = generate_cards._human_config_for_rubric(conn, domain_id, rubric)
    if rubric is not None and cfg["name"] != rubric:
        available = sorted(
            {
                row["name"]
                for row in conn.execute(
                    "SELECT t.name AS name FROM job_configuration c "
                    "JOIN eval_template t ON t.id = c.template_id "
                    "WHERE c.status='active' AND c.rater_type='human'"
                ).fetchall()
            }
        )
        raise ValueError(
            f"rubric {rubric!r} matches no active human job configuration; "
            f"available: {available}. Refusing to author branches under "
            f"{cfg['name']!r}, which is an ordering nobody asked for"
        )
    return cfg


def _load(domain, rubric: str | None):
    """(domain_id, domain_name, pool) for a domain, rebuilt through
    bin.generate_cards so the tree keeps ONE loader for the pending queue.
    """
    domain_id, domain_name = _resolve_domain(domain)
    conn = dbutil.connect()
    try:
        cfg = _config_for(conn, domain_id, rubric)
        from bin import generate_cards

        pool = generate_cards._load_pool(conn, domain_id, cfg)
    finally:
        conn.close()
    return domain_id, domain_name, pool


def pool_id_for(domain_id: int, pool: swiss.Pool) -> str:
    return f"domain:{domain_id}:{pool.rubric_id}:v{pool.rubric_version}"


def queue(
    domain,
    *,
    rubric: str | None = None,
    min_played: int = MIN_PLAYED_FOR_A_POSITION,
    limit: int | None = None,
) -> list[QueueEntry]:
    """The implementation queue for a domain: settled items, best first."""
    domain_id, _name, pool = _load(domain, rubric)
    return queue_from_pool(
        pool,
        pool_id=pool_id_for(domain_id, pool),
        min_played=min_played,
        limit=limit,
    )


def claimed_keys(domain_id: int) -> set[str]:
    """Dispatch keys already handed off, failures excluded (nothing was authored)."""
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT dispatch_key FROM work_dispatch WHERE domain_id=? AND outcome <> ?",
            (domain_id, OUTCOME_FAILED),
        ).fetchall()
    return {r["dispatch_key"] for r in rows}


def _pair_keys_of(conn, dispatch_id: int) -> list[str]:
    return [
        r["pair_key"]
        for r in conn.execute(
            "SELECT pair_key FROM work_dispatch_pair WHERE dispatch_id=? "
            "ORDER BY pair_key",
            (dispatch_id,),
        ).fetchall()
    ]


def dispatched(domain=None) -> list[dict]:
    """The dispatch ledger, oldest first, with each row's pair keys."""
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        where, params = (
            ("", ())
            if domain is None
            else (" WHERE domain_id=?", (_resolve_domain(domain)[0],))
        )
        rows = conn.execute(
            f"SELECT * FROM work_dispatch{where} ORDER BY id", params
        ).fetchall()
        return [dict(row, pair_keys=_pair_keys_of(conn, row["id"])) for row in rows]


def standing_for_branch(fix_branch_id: int) -> dict | None:
    """The standing recorded for the item a branch implements
    (the campaign validator records it as ranking evidence). ``None``: not from a
    tournament, a legitimate case. A ledger row without a persisted pool id
    is refused BY NAME.
    """
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT * FROM work_dispatch WHERE fix_branch_id=? "
            "ORDER BY id DESC LIMIT 1",
            (fix_branch_id,),
        ).fetchone()
        if row is None:
            return None
        pair_keys = _pair_keys_of(conn, row["id"])
    if not row["pool_id"]:
        raise ValueError(
            f"work_dispatch row {row['id']} for fix_branch {fix_branch_id} "
            "carries no pool_id: it was written before the dispatch ledger "
            "recorded the return edge, so the pool it was ranked in is not "
            "known and no ranking evidence can honestly be keyed to it"
        )
    return {
        "points": row["points"],
        "played": row["played"],
        "rank": row["standing_rank"],
        "rounds": row["rounds"],
        "pool_id": row["pool_id"],
        "pair_keys": pair_keys,
    }


@dataclass(frozen=True)
class Claim:
    """``status``: ``claimed`` (``dispatch_id`` names the ledger row),
    ``already-dispatched`` (another row holds the key), or
    ``discarded-since-queued`` (a judge ejected the item mid-run).
    """

    status: str
    dispatch_id: int | None = None
    detail: str = ""
    recovered: bool = False


@contextmanager
def _domain_dispatch_lock(domain_id: int):
    """Advisory per-domain lease held by the unattended worker for its whole
    serial dispatch; the kernel releases it on process death, so a
    replacement may re-adopt a ``claimed`` row SQLite cannot prove orphaned.
    """
    lock_dir = dbutil.data_home() / "dispatch-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / f"domain-{domain_id}.lock").open("a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _recover_claim(
    conn: sqlite3.Connection,
    domain_id: int,
    entry: QueueEntry,
    *,
    branch_name: str,
    workorder_ref: str,
    source: str,
) -> Claim | None:
    """Re-adopt the exact unresolved row, or refuse changed inputs."""
    row = conn.execute(
        "SELECT * FROM work_dispatch WHERE domain_id=? AND dispatch_key=? "
        "AND outcome=? ORDER BY id DESC LIMIT 1",
        (domain_id, entry.key, OUTCOME_CLAIMED),
    ).fetchone()
    if row is None:
        return None

    expected = {
        "item_id": entry.item_id,
        "pool_id": entry.standing.pool_id,
        "standing_rank": entry.rank,
        "points": entry.points,
        "played": entry.played,
        "rounds": entry.standing.rounds,
        "work_type": entry.work_type,
        "destination": entry.destination,
        "workorder_ref": workorder_ref,
        "branch_name": branch_name,
    }
    changed = [name for name, value in expected.items() if row[name] != value]
    if changed:
        raise RuntimeError(
            f"work_dispatch row {row['id']} is unresolved but its immutable "
            f"claim no longer matches {', '.join(changed)}; refusing to "
            "re-adopt it or consume a later standing"
        )
    detail = (
        f"re-adopted unresolved work_dispatch row {row['id']} under the "
        f"exclusive domain-{domain_id} recovery lease"
    )
    conn.execute(
        "INSERT INTO work_dispatch_recovery(dispatch_id,source,detail) VALUES (?,?,?)",
        (row["id"], source, detail),
    )
    return Claim(
        status=OUTCOME_CLAIMED,
        dispatch_id=int(row["id"]),
        detail=detail,
        recovered=True,
    )


def _recovery_first_entries(
    domain_id: int, entries: list[QueueEntry]
) -> list[QueueEntry]:
    """Order every unresolved durable claim (by ledger id) before any new
    claim; refuse the whole beat if one no longer belongs to the current
    bounded queue.
    """
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT id,dispatch_key FROM work_dispatch "
            "WHERE domain_id=? AND outcome=? ORDER BY id",
            (domain_id, OUTCOME_CLAIMED),
        ).fetchall()
    if not rows:
        return entries

    by_key = {entry.key: entry for entry in entries}
    missing = [row for row in rows if row["dispatch_key"] not in by_key]
    if missing:
        claims = ", ".join(f"{row['id']}:{row['dispatch_key'][:12]}" for row in missing)
        raise RuntimeError(
            f"unresolved work_dispatch claim(s) {claims} are outside the "
            "current bounded queue; refusing to take a new claim"
        )

    claimed_keys = {row["dispatch_key"] for row in rows}
    return [by_key[row["dispatch_key"]] for row in rows] + [
        entry for entry in entries if entry.key not in claimed_keys
    ]


def _claim(
    domain_id: int,
    entry: QueueEntry,
    *,
    rubric: str | None,
    branch_name: str,
    workorder_ref: str,
    recover_unresolved: bool = False,
    recovery_source: str = "campaign-automation-worker",
) -> Claim:
    """Take ownership of ONE item before any backend runs, re-reading in the
    claim transaction what can invalidate a minutes-old snapshot: the pool
    (an item discarded since queueing leaves without a branch) and the
    UNIQUE index (a lost race reports ``already-dispatched`` instead of
    raising IntegrityError).
    """
    from bin import generate_cards

    assert entry.destination in DESTINATIONS, (
        f"{entry.destination!r} is not a destination; every item goes to "
        f"exactly one of {DESTINATIONS}"
    )
    conn = dbutil.connect()
    conn.isolation_level = None
    try:
        _ensure_schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        cfg = _config_for(conn, domain_id, rubric)
        pool = generate_cards._load_pool(conn, domain_id, cfg)
        item = pool.items.get(entry.item_id)
        if item is None or dispatch_key(item.content) != entry.key:
            conn.execute("ROLLBACK")
            raise RuntimeError(
                "selected dispatch payload no longer matches its immutable snapshot"
            )
        if entry.item_id in pool.discarded:
            conn.execute("ROLLBACK")
            dropped = pool.discarded[entry.item_id]
            return Claim(
                status=OUTCOME_DISCARDED_SINCE_QUEUED,
                detail=(
                    f"{dropped.verdict} in round {dropped.round} landed after "
                    "this run read the queue; a discarded item is never "
                    "dispatched"
                ),
            )
        try:
            cur = conn.execute(
                "INSERT INTO work_dispatch(domain_id, dispatch_key, item_id, "
                "pool_id, standing_rank, points, played, rounds, work_type, "
                "destination, outcome, workorder_ref, branch_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    domain_id,
                    entry.key,
                    entry.item_id,
                    entry.standing.pool_id,
                    entry.rank,
                    entry.points,
                    entry.played,
                    entry.standing.rounds,
                    entry.work_type,
                    entry.destination,
                    OUTCOME_CLAIMED,
                    workorder_ref,
                    branch_name,
                ),
            )
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            if recover_unresolved:
                conn.execute("BEGIN IMMEDIATE")
                recovered = _recover_claim(
                    conn,
                    domain_id,
                    entry,
                    branch_name=branch_name,
                    workorder_ref=workorder_ref,
                    source=recovery_source,
                )
                if recovered is not None:
                    conn.execute("COMMIT")
                    return recovered
                conn.execute("ROLLBACK")
            holder = conn.execute(
                "SELECT id FROM work_dispatch WHERE domain_id=? "
                "AND dispatch_key=? AND outcome<>? ORDER BY id DESC LIMIT 1",
                (domain_id, entry.key, OUTCOME_FAILED),
            ).fetchone()
            return Claim(
                status=OUTCOME_ALREADY_DISPATCHED,
                dispatch_id=int(holder["id"]) if holder is not None else None,
                detail=_claim_holder(conn, domain_id, entry.key),
            )
        dispatch_id = cur.lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO work_dispatch_pair(dispatch_id, pair_key) "
            "VALUES (?, ?)",
            [(dispatch_id, key) for key in entry.standing.pair_keys],
        )
        conn.execute("COMMIT")
        return Claim(status=OUTCOME_CLAIMED, dispatch_id=dispatch_id)
    finally:
        conn.close()


def _claim_holder(conn, domain_id: int, key: str) -> str:
    """Operator-facing reason an item is already dispatched; an UNRESOLVED
    claim means a killed run may have left the named branch in git with
    nothing else recorded.
    """
    row = conn.execute(
        "SELECT id, outcome, branch_name FROM work_dispatch "
        "WHERE domain_id=? AND dispatch_key=? AND outcome <> ? "
        "ORDER BY id DESC LIMIT 1",
        (domain_id, key, OUTCOME_FAILED),
    ).fetchone()
    if row is None:
        return "claimed by an earlier dispatch"
    if row["outcome"] == OUTCOME_CLAIMED:
        return (
            f"work_dispatch row {row['id']} still holds an UNRESOLVED claim on "
            f"branch {row['branch_name'] or '(none)'}: an earlier run was "
            "interrupted between claiming this item and finishing it"
        )
    return f"work_dispatch row {row['id']} already recorded {row['outcome']}"


def _resolve(
    dispatch_id: int,
    *,
    outcome: str,
    branch_name: str | None = None,
    fix_branch_id: int | None = None,
    authoring_id: int | None = None,
    author_attempt_id: int | None = None,
    author_attempt_ordinal: int | None = None,
    author_dispatch_id: int | None = None,
    author_context_digest: str | None = None,
    refusal_id: int | None = None,
    detail: str = "",
) -> None:
    """Move a claim to its ONE terminal outcome."""
    assert outcome in TERMINAL_OUTCOMES, (
        f"{outcome!r} is not a terminal dispatch outcome; "
        f"{OUTCOME_ALREADY_DISPATCHED} and {OUTCOME_DISCARDED_SINCE_QUEUED} "
        "are reports about a row that was never taken, never a row's state"
    )
    with dbutil.connect() as conn:
        _ensure_schema(conn)
        cur = conn.execute(
            "UPDATE work_dispatch SET outcome=?, "
            "branch_name=COALESCE(?, branch_name), fix_branch_id=?, "
            "authoring_id=?, author_attempt_id=?, author_attempt_ordinal=?, "
            "author_dispatch_id=?, author_context_digest=?, refusal_id=?, detail=? "
            "WHERE id=? AND outcome=?",
            (
                outcome,
                branch_name,
                fix_branch_id,
                authoring_id,
                author_attempt_id,
                author_attempt_ordinal,
                author_dispatch_id,
                author_context_digest,
                refusal_id,
                detail,
                dispatch_id,
                OUTCOME_CLAIMED,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError(
                f"work_dispatch row {dispatch_id} is not an open claim; a "
                "dispatch beat resolves exactly once"
            )
        conn.commit()


def branch_name_for(
    entry: QueueEntry, *, domain_id: int, prefix: str = DEFAULT_BRANCH_PREFIX
) -> str:
    """Deterministic (a re-dispatch collides in git even without the ledger)
    and domain-scoped (the same text in two domains does not).
    """
    return f"{prefix}/d{domain_id}-{entry.key[:12]}"


def author_context_for(
    entry: QueueEntry, *, domain_name: str, dispatch_id: int | None = None
) -> dict:
    """Env for a command backend; carries the standing but not the work order
    body (the backend reads that from the queue).
    """
    context = {
        "WORKORDER_DOMAIN": domain_name,
        "WORKORDER_KEY": entry.key,
        "WORKORDER_ITEM_ID": entry.item_id,
        "WORKORDER_POOL_ID": entry.standing.pool_id,
        "WORKORDER_TITLE": entry.title,
        "WORKORDER_WORK_TYPE": entry.work_type,
        "WORKORDER_RANK": str(entry.rank),
        "WORKORDER_POINTS": str(entry.points),
        "WORKORDER_PLAYED": str(entry.played),
    }
    if dispatch_id is not None:
        context["WORKORDER_DISPATCH_ID"] = str(dispatch_id)
    return context


def _rev(repo_path: str, ref: str) -> str:
    from bin import branch_author

    return branch_author._git(repo_path, "rev-parse", "--verify", f"{ref}^{{commit}}")


def _recorded_authorship(
    repo_path: str, branch_name: str, base_ref: str
) -> dict | None:
    """Return complete authoring left between DB registration and resolution."""
    resolved_repo = str(Path(repo_path).resolve())
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT f.id AS fix_branch_id,f.base_sha,f.head_sha,f.patch_digest,"
            "a.id AS authoring_id,a.backend,a.base_sha AS authored_base,"
            "a.head_sha AS authored_head,a.patch_digest AS authored_patch,"
            "a.author_attempt_id,aa.ordinal AS author_attempt_ordinal,"
            "aa.dispatch_id AS author_dispatch_id,"
            "aa.author_context_digest,e.kind AS author_attempt_outcome "
            "FROM fix_branch f LEFT JOIN branch_authoring a "
            "ON a.fix_branch_id=f.id "
            "LEFT JOIN branch_author_attempt aa ON aa.id=a.author_attempt_id "
            "LEFT JOIN branch_author_attempt_event e ON e.attempt_id=aa.id "
            "WHERE f.repo_path=? AND f.branch_name=? "
            "ORDER BY a.id DESC LIMIT 1",
            (resolved_repo, branch_name),
        ).fetchone()
    if row is None:
        return None
    if row["authoring_id"] is None:
        raise AuthoringError(
            f"recovered branch {branch_name!r} has fix_branch provenance but "
            "no branch_authoring row; preserving it for inspection"
        )
    if (
        row["base_sha"] != row["authored_base"]
        or row["head_sha"] != row["authored_head"]
        or row["patch_digest"] != row["authored_patch"]
    ):
        raise AuthoringError(
            f"recovered branch {branch_name!r} has disagreeing fix_branch and "
            "branch_authoring provenance; preserving it for inspection"
        )
    if row["author_attempt_id"] is None or row["author_attempt_outcome"] != "candidate":
        raise AuthoringError(
            f"recovered branch {branch_name!r} has no exact producing author "
            "attempt; preserving it for inspection"
        )
    if row["base_sha"] != _rev(repo_path, base_ref) or row["head_sha"] != _rev(
        repo_path, f"refs/heads/{branch_name}"
    ):
        raise AuthoringError(
            f"recovered branch {branch_name!r} no longer matches its requested "
            "base and recorded head; preserving it for inspection"
        )
    return dict(row)


def _prepare_recovered_branch(repo_path: str, base_ref: str, branch_name: str) -> None:
    """Remove only a provably empty interrupted branch; preserve real work."""
    from bin import branch_author, fix_branches

    if not branch_author._branch_exists(repo_path, branch_name):
        return
    if _rev(repo_path, f"refs/heads/{branch_name}") != _rev(repo_path, base_ref):
        raise AuthoringError(
            f"interrupted branch {branch_name!r} contains unrecorded commits; "
            "preserving it for inspection instead of overwriting author work"
        )
    with fix_branches.branch_ref_lock(repo_path):
        # Re-prove emptiness after taking the same lock used by branch creation
        # and repair CAS. The optimistic check above is only an early exit.
        if _rev(repo_path, f"refs/heads/{branch_name}") != _rev(repo_path, base_ref):
            raise AuthoringError(
                f"interrupted branch {branch_name!r} changed before cleanup; "
                "preserving it for inspection instead of deleting author work"
            )
        branch_author._git(repo_path, "worktree", "prune")
        try:
            branch_author._git(repo_path, "branch", "-D", branch_name)
        except ValueError as exc:
            raise AuthoringError(
                f"interrupted empty branch {branch_name!r} is still attached to a "
                f"worktree; preserving it for inspection ({exc})"
            ) from None


def _record_of(
    entry: QueueEntry, *, outcome: str, destination: str | None = None, **fields
) -> DispatchRecord:
    return DispatchRecord(
        key=entry.key,
        item_id=entry.item_id,
        rank=entry.rank,
        work_type=entry.work_type,
        destination=destination or entry.destination,
        outcome=outcome,
        title=entry.title,
        **fields,
    )


def _settle(
    records: list[DispatchRecord],
    entry: QueueEntry,
    branch: str,
    dispatch_id: int,
    outcome: str,
    *,
    human: bool = False,
    **fields,
) -> None:
    """Resolve the claim and record it; ``human`` routes the record."""
    _resolve(dispatch_id, outcome=outcome, **fields)
    records.append(
        _record_of(
            entry,
            outcome=outcome,
            destination=DEST_HUMAN_QUEUE if human else None,
            branch_name=branch,
            dispatch_id=dispatch_id,
            **fields,
        )
    )


def _require_repo_for(
    entries: list[QueueEntry], repo_path: str | None, base_ref: str
) -> None:
    """Refuse BEFORE claiming anything: a missing repo, a non-repo, or a base
    ref naming no commit fails every item, not one, and checking inside the
    loop left half-dispatched domains. Neither ``min_played`` nor ``limit``
    dodges this.
    """
    authorable = [e for e in entries if e.destination == DEST_BRANCH_AUTHOR]
    if not authorable:
        return
    if repo_path is None:
        ranks = ", ".join(f"rank {e.rank} ({e.work_type})" for e in authorable[:5])
        raise ValueError(
            f"{len(authorable)} of {len(entries)} queued items are authorable "
            f"[{ranks}] but dispatch_domain got no repo_path; pass one. "
            "Nothing was claimed: a run that cannot author is refused before "
            "it takes any item off the queue"
        )
    try:
        _rev(repo_path, base_ref)
    except ValueError as exc:
        raise ValueError(
            f"cannot author from {base_ref!r} in {repo_path!r} ({exc}); "
            "nothing was claimed"
        ) from None


def run_exit_code(records: list[DispatchRecord]) -> int:
    """0 unless the run authored NOTHING and failed at something; one failure
    among authored branches is not a failed run.
    """
    outcomes = {r.outcome for r in records}
    return int(OUTCOME_FAILED in outcomes and OUTCOME_AUTHORED not in outcomes)


def _dispatch_domain_unlocked(
    domain,
    *,
    repo_path: str | None = None,
    base_ref: str = "HEAD",
    backend: str = "fixture",
    backend_config: dict | None = None,
    backend_config_for: Callable[[QueueEntry], dict] | None = None,
    rubric: str | None = None,
    min_played: int = MIN_PLAYED_FOR_A_POSITION,
    limit: int | None = None,
    branch_prefix: str = DEFAULT_BRANCH_PREFIX,
    allow_unresolved: bool = False,
    recover_unresolved: bool = False,
    recovery_source: str = "campaign-automation-worker",
    selected_entries: list[QueueEntry] | None = None,
    on_dispatch: Callable[[QueueEntry, int, str], None] | None = None,
) -> list[DispatchRecord]:
    """Hand every settled item of ``domain`` to its destination, best first;
    one DispatchRecord per queue entry in standings order. Stops at
    authoring (validation and shipping are separate beats). Each item is
    CLAIMED before its backend runs, so the answer is one of: authored,
    routed-to-human, failed, already-dispatched, discarded-since-queued.
    Refuses before the loop when the run could not finish (see
    :func:`_require_repo_for`). ``backend_config_for`` overrides
    ``backend_config`` per item.
    """
    from bin import branch_author

    init()
    domain_id, domain_name, pool = _load(domain, rubric)
    if selected_entries is None:
        entries = queue_from_pool(
            pool,
            pool_id=pool_id_for(domain_id, pool),
            min_played=min_played,
            limit=limit,
        )
    else:
        if limit is not None:
            raise ValueError("selected dispatch cannot also specify a standings limit")
        entries = list(selected_entries)
        if not entries or any(not isinstance(entry, QueueEntry) for entry in entries):
            raise ValueError("selected dispatch requires QueueEntry values")
        if len({entry.item_id for entry in entries}) != len(entries):
            raise ValueError("selected dispatch contains duplicate item identities")
        for entry in entries:
            item = pool.items.get(entry.item_id)
            if item is None or dispatch_key(item.content) != entry.key:
                raise RuntimeError(
                    "selected dispatch payload no longer matches its immutable snapshot"
                )
    _require_repo_for(entries, repo_path, base_ref)
    if recover_unresolved and selected_entries is None:
        entries = _recovery_first_entries(domain_id, entries)
    records: list[DispatchRecord] = []

    for entry in entries:
        branch = (
            branch_name_for(entry, domain_id=domain_id, prefix=branch_prefix)
            if entry.destination == DEST_BRANCH_AUTHOR
            else ""
        )
        claim = _claim(
            domain_id,
            entry,
            rubric=rubric,
            branch_name=branch,
            workorder_ref=entry.item_id,
            recover_unresolved=recover_unresolved,
            recovery_source=recovery_source,
        )
        exact_dispatch_id = claim.dispatch_id if selected_entries is not None else None
        if exact_dispatch_id is not None and on_dispatch is not None:
            # Bind the exact durable claim before a backend starts. If the
            # callback dies, the open claim itself remains recoverable.
            on_dispatch(entry, int(exact_dispatch_id), claim.status)
        if claim.status != OUTCOME_CLAIMED:
            records.append(
                _record_of(
                    entry,
                    outcome=claim.status,
                    detail=claim.detail,
                    dispatch_id=exact_dispatch_id,
                )
            )
            continue
        dispatch_id = claim.dispatch_id
        settle = partial(_settle, records, entry, branch, dispatch_id)

        # An archived refusal is authoritative: the earlier failed attempt was
        # a false premise, not a retryable backend fault, so this fresh claim
        # goes to the same human queue before a VM consumes another attempt.
        prior_refusals = branch_author.refusals(entry.item_id)
        if prior_refusals:
            prior = prior_refusals[-1]
            settle(
                OUTCOME_ROUTED_TO_HUMAN,
                human=True,
                refusal_id=int(prior["id"]),
                detail=(
                    f"previously routed to human by refusal {prior['id']}: "
                    f"{prior['detail']}"
                ),
            )
            continue

        if entry.destination == DEST_HUMAN_QUEUE:
            refusal_id = branch_author.route_to_human(
                entry.work_type or "(undeclared)",
                workorder_ref=entry.item_id,
                detail=(
                    f"rank {entry.rank} in {entry.standing.pool_id}: "
                    "not a mechanically authorable work type"
                ),
            )
            settle(
                OUTCOME_ROUTED_TO_HUMAN,
                refusal_id=refusal_id,
                detail=f"work_type {entry.work_type or '(undeclared)'}",
            )
            continue

        assert entry.work_type in AUTHORABLE_WORK_TYPES, (
            f"refusing to author work_type {entry.work_type!r}: dispatch is "
            "fail-closed on work type because is_authorable(None) fails open "
            "for callers that carry none, and an investigation handed to a "
            "backend does not fail — it produces an empty commit"
        )
        config = (
            backend_config_for(entry)
            if backend_config_for is not None
            else (backend_config or {})
        )
        try:
            authored = (
                _recorded_authorship(repo_path, branch, base_ref)
                if claim.recovered
                else None
            )
            if authored is None:
                if (
                    claim.recovered
                    and branch_author.get_author_transition(repo_path, branch) is None
                ):
                    # Only pre-transition versions can leave a bare empty ref.
                    _prepare_recovered_branch(repo_path, base_ref, branch)
                authored = branch_author.author_branch(
                    repo_path,
                    base_ref=base_ref,
                    branch_name=branch,
                    backend=backend,
                    backend_config=config,
                    workorder_files=entry.workorder_files,
                    workorder_ref=entry.item_id,
                    work_type=entry.work_type,
                    allow_unresolved=allow_unresolved,
                    author_context=author_context_for(
                        entry, domain_name=domain_name, dispatch_id=dispatch_id
                    ),
                )
        except NotAuthorable as exc:
            settle(
                OUTCOME_ROUTED_TO_HUMAN,
                human=True,
                refusal_id=exc.refusal_id,
                detail=str(exc),
            )
            continue
        except WorkOrderRefused as exc:
            detail = f"backend refuted the work-order contract: {exc}"
            refusal_id = exc.refusal_id
            if refusal_id is None:
                refusal_id = branch_author.route_to_human(
                    entry.work_type,
                    workorder_ref=entry.item_id,
                    repo_path=repo_path,
                    branch_name=branch,
                    detail=detail,
                )
            settle(
                OUTCOME_ROUTED_TO_HUMAN,
                human=True,
                refusal_id=refusal_id,
                detail=detail,
            )
            continue
        except (AuthoringError, ValueError) as exc:
            transition = branch_author.get_author_transition(repo_path, branch)
            if transition is not None and transition["terminal_kind"] is None:
                attempts = branch_author.author_attempts(int(transition["id"]))
                if attempts and attempts[-1]["terminal_kind"] in (None, "candidate"):
                    # The backend intent or candidate is still durable. Resolving this
                    # dispatch as failed would force a new dispatch id that the exact
                    # open attempt must reject. Keep the claim for same-id recovery.
                    raise
            settle(OUTCOME_FAILED, detail=f"{type(exc).__name__}: {exc}")
            if claim.recovered:
                break
            continue

        detail = f"{authored['base_sha'][:12]}..{authored['head_sha'][:12]}"
        if claim.recovered:
            detail += " (recovered claim)"
        settle(
            OUTCOME_AUTHORED,
            fix_branch_id=authored["fix_branch_id"],
            authoring_id=authored["authoring_id"],
            author_attempt_id=authored["author_attempt_id"],
            author_attempt_ordinal=authored["author_attempt_ordinal"],
            author_dispatch_id=int(authored["author_dispatch_id"]),
            author_context_digest=authored["author_context_digest"],
            detail=detail,
        )
    return records


def dispatch_domain(domain, **kwargs) -> list[DispatchRecord]:
    """Dispatch settled items (see :func:`_dispatch_domain_unlocked` for the
    keywords). Normal callers never reuse an existing claim;
    ``recover_unresolved`` (the singleton unattended worker) holds the domain
    lease for the serial run, reuses only an exact unresolved row, and
    appends a recovery event.
    """
    init()
    with _domain_dispatch_lock(_resolve_domain(domain)[0]):
        return _dispatch_domain_unlocked(domain, **kwargs)


def dispatch_selected(
    domain, entries: list[QueueEntry], **kwargs
) -> list[DispatchRecord]:
    """Dispatch exactly an already-persisted standings selection.

    This never substitutes a later top-N slice. ``on_dispatch`` runs after the
    durable claim and before routing or authoring, so a coordinator can bind
    ownership crash-safely. Existing successful claims carry their exact id;
    failed attempts remain retryable and receive a new append-only row.
    """
    if "selected_entries" in kwargs or "limit" in kwargs:
        raise TypeError(
            "dispatch_selected owns selected_entries and does not accept limit"
        )
    init()
    with _domain_dispatch_lock(_resolve_domain(domain)[0]):
        return _dispatch_domain_unlocked(
            domain, selected_entries=list(entries), **kwargs
        )


def main(argv: list[str] | None = None) -> int:
    rubric, limit = ("--rubric", {}), ("--limit", {"type": int})
    min_played = ("--min-played", {"type": int, "default": MIN_PLAYED_FOR_A_POSITION})
    p = subcommands(
        __doc__.splitlines()[0],
        [
            (
                "queue",
                ["--domain", rubric, limit, min_played],
                "the settled items, in standings order",
            ),
            (
                "run",
                [
                    "--domain",
                    ("--repo", {}),
                    ("--base-ref", {"default": "HEAD"}),
                    ("--backend", {"default": "fixture"}),
                    ("--backend-config", {"help": "JSON file for the backend"}),
                    rubric,
                    limit,
                    min_played,
                    ("--branch-prefix", {"default": DEFAULT_BRANCH_PREFIX}),
                    ("--allow-unresolved", {"action": "store_true"}),
                ],
                "dispatch the settled items",
            ),
            ("log", [("--domain", {})], "the dispatch ledger for a domain"),
        ],
        prog="dispatch.py",
    )
    args = p.parse_args(argv)
    try:
        if args.cmd == "queue":
            dbutil.print_json(
                [
                    e.to_dict()
                    for e in queue(
                        args.domain,
                        rubric=args.rubric,
                        limit=args.limit,
                        min_played=args.min_played,
                    )
                ]
            )
        elif args.cmd == "run":
            config = {}
            if args.backend_config:
                with open(args.backend_config) as fh:
                    config = json.load(fh)
            records = dispatch_domain(
                args.domain,
                repo_path=args.repo,
                base_ref=args.base_ref,
                backend=args.backend,
                backend_config=config,
                rubric=args.rubric,
                limit=args.limit,
                min_played=args.min_played,
                branch_prefix=args.branch_prefix,
                allow_unresolved=args.allow_unresolved,
            )
            dbutil.print_json([r.to_dict() for r in records])
            code = run_exit_code(records)
            if code:
                for record in records:
                    if record.outcome == OUTCOME_FAILED:
                        print(
                            f"failed: rank {record.rank} {record.title}: "
                            f"{record.detail}",
                            file=sys.stderr,
                        )
                print(
                    "error: nothing was authored and every attempt failed",
                    file=sys.stderr,
                )
            return code
        elif args.cmd == "log":
            dbutil.print_json(dispatched(args.domain))
    except (ValueError, LookupError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
