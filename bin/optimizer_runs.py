"""Persistent registry for async optimizer runs (table ``optimizer_run`` in the fabric
DB, shared with Elixir): the runner writes status (running|done|error|canceled), log,
exit_code and result JSON; the LiveView polls it.
"""
from __future__ import annotations

import json

from bin import dbutil

_SCHEMA = """
CREATE TABLE IF NOT EXISTS optimizer_run (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    domain       TEXT    NOT NULL,
    target       TEXT    NOT NULL,
    rubric       TEXT,
    prompt_name  TEXT,
    status       TEXT    NOT NULL DEFAULT 'running',
    exit_code    INTEGER,
    log          TEXT    NOT NULL DEFAULT '',
    result       TEXT,
    started_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_optimizer_run_domain ON optimizer_run(domain);
CREATE INDEX IF NOT EXISTS idx_optimizer_run_status ON optimizer_run(status);
"""

def init() -> None:
    """Create the optimizer_run table if missing. Idempotent."""
    with dbutil.connect() as conn:
        conn.executescript(_SCHEMA)

def start(*, domain: str, target: str, rubric: str | None = None,
          prompt_name: str | None = None) -> int:
    """Create a new running optimizer-run row, return its id."""
    init()
    with dbutil.connect() as conn:
        cur = conn.execute(
            "INSERT INTO optimizer_run(domain, target, rubric, prompt_name) "
            "VALUES (?, ?, ?, ?)",
            (domain, target, rubric, prompt_name),
        )
        return cur.lastrowid

def append_log(run_id: int, line: str) -> None:
    """Append one line to the run's log buffer."""
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE optimizer_run SET log = log || ? WHERE id = ?",
            (line + "\n", run_id),
        )

def finish(run_id: int, *, status: str, exit_code: int | None = None,
           result: dict | None = None) -> None:
    """Mark the run finished. status ∈ {done, error, canceled}."""
    if exit_code is None:
        exit_code = 0 if status == "done" else 1
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE optimizer_run "
            "SET status = ?, exit_code = ?, result = ?, "
            "    finished_at = datetime('now') "
            "WHERE id = ?",
            (status, exit_code, json.dumps(result) if result is not None else None, run_id),
        )

def _select(where: str, params: tuple) -> list[dict]:
    with dbutil.connect() as conn:
        rows = conn.execute(f"SELECT * FROM optimizer_run WHERE {where}", params).fetchall()
        return [_row_to_dict(r) for r in rows]

def get(run_id: int) -> dict | None:
    return next(iter(_select("id = ?", (run_id,))), None)

def list_for_domain(domain: str, *, limit: int = 50) -> list[dict]:
    return _select("domain = ? ORDER BY id DESC LIMIT ?", (domain, limit))

def latest(*, domain: str, target: str) -> dict | None:
    return next(iter(_select("domain = ? AND target = ? ORDER BY id DESC LIMIT 1",
                             (domain, target))), None)

def _row_to_dict(row) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    if d.get("result"):
        try:
            d["result"] = json.loads(d["result"])
        except (TypeError, ValueError):
            pass
    return d
