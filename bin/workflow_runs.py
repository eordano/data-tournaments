"""workflow_run: queryable projection of Temporal release-workflow state (ADR 0001 §4
step 6).

Temporal is the source of truth; written ONLY by Python Activities (never workflow
bodies or Elixir), mirroring bin/optimizer_runs.py. If lost it can be rebuilt from
Temporal history.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from bin import dbutil
from bin.catalog import init

TERMINAL_STATUSES = ("done", "simulated", "failed", "canceled", "rolled-back")
STATUSES = ("running", "awaiting-approval") + TERMINAL_STATUSES

def start(
    *,
    temporal_workflow_id: str,
    temporal_run_id: str,
    spec_digest: str | None = None,
    environment_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    """Idempotent on (workflow_id, run_id): retried Activities get the existing row id."""
    init()
    with dbutil.connect() as conn:
        existing = conn.execute(
            "SELECT id FROM workflow_run "
            "WHERE temporal_workflow_id=? AND temporal_run_id=?",
            (temporal_workflow_id, temporal_run_id),
        ).fetchone()
        if existing:
            return int(existing["id"])
        cur = conn.execute(
            "INSERT INTO workflow_run(spec_digest, temporal_workflow_id, "
            "temporal_run_id, environment_id, detail) VALUES (?, ?, ?, ?, ?)",
            (
                spec_digest,
                temporal_workflow_id,
                temporal_run_id,
                environment_id,
                json.dumps(detail or {}),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)

def record_stage(
    run_id: int,
    *,
    stage: str,
    status: str,
    detail: dict[str, Any] | None = None,
    event_key: str | None = None,
) -> None:
    """Append one stage, idempotently when its durable Activity key is supplied.

    Direct legacy callers that omit ``event_key`` retain append-every-call
    semantics. Temporal Activities supply a stable key so a commit followed by
    a lost Activity response cannot duplicate the projection on retry.
    """
    if event_key is not None and (
        not isinstance(event_key, str)
        or event_key != event_key.strip()
        or not event_key
        or len(event_key) > 1024
        or "\x00" in event_key
    ):
        raise ValueError("event_key must be a non-empty bounded string without NUL")
    projected = {"stage": stage, "status": status}
    if detail:
        projected["detail"] = detail
    if event_key is not None:
        projected["event_key"] = event_key
    with dbutil.connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT stage_history FROM workflow_run WHERE id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"workflow_run id {run_id} not found")
        history = json.loads(row["stage_history"])
        if event_key is not None:
            existing = next(
                (item for item in history if item.get("event_key") == event_key),
                None,
            )
            if existing is not None:
                comparable = {key: value for key, value in existing.items() if key != "at"}
                if comparable != projected:
                    raise ValueError("stage event_key already identifies different content")
                conn.commit()
                return
        entry = {**projected, "at": dbutil.now_iso()}
        history.append(entry)
        conn.execute(
            "UPDATE workflow_run SET stage_history=? WHERE id=?",
            (json.dumps(history), run_id),
        )
        conn.commit()

def set_status(
    run_id: int, status: str, *, detail: dict[str, Any] | None = None
) -> None:
    """Terminal statuses are sticky (a late retried update cannot flip
    done/failed/rolled-back back to running) and stamp finished_at."""
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}; expected one of {STATUSES}")
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT status, detail FROM workflow_run WHERE id=?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"workflow_run id {run_id} not found")
        if row["status"] in TERMINAL_STATUSES:
            return
        merged = json.loads(row["detail"])
        if detail:
            merged.update(detail)
        if status in TERMINAL_STATUSES:
            conn.execute(
                "UPDATE workflow_run SET status=?, detail=?, finished_at=? "
                "WHERE id=?",
                (status, json.dumps(merged), dbutil.now_iso(), run_id),
            )
        else:
            conn.execute(
                "UPDATE workflow_run SET status=?, detail=? WHERE id=?",
                (status, json.dumps(merged), run_id),
            )
        conn.commit()

def _select(where: str, args: tuple) -> list[dict[str, Any]]:
    with dbutil.connect() as conn:
        rows = conn.execute(f"SELECT * FROM workflow_run {where}", args).fetchall()
    return [_to_dict(r) for r in rows]

def get(run_id: int) -> dict[str, Any] | None:
    rows = _select("WHERE id=?", (run_id,))
    return rows[0] if rows else None

def get_by_workflow_id(temporal_workflow_id: str) -> list[dict[str, Any]]:
    """All runs for a workflow id, newest first."""
    return _select("WHERE temporal_workflow_id=? ORDER BY id DESC", (temporal_workflow_id,))

def list_runs(
    *, status: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    where = "WHERE status=? " if status else ""
    args = (status,) if status else ()
    return _select(where + "ORDER BY id DESC LIMIT ?", args + (int(limit),))

def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["detail"] = json.loads(d["detail"])
    d["stage_history"] = json.loads(d["stage_history"])
    return d
