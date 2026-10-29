"""The one fabric-DB access layer: data home, judgements.db path, connections, row and
timestamp helpers. Import-time side-effect free; every bin/ module imports from here."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BUSY_TIMEOUT_SECONDS = 5.0

def data_home() -> Path:
    return Path(os.environ.get("DATA_TOURNAMENTS_HOME", "/tmp/data-tournaments"))

def db_path() -> Path:
    return data_home() / "judgements.db"

class ClosingConnection(sqlite3.Connection):
    """``with`` also closes (stock sqlite3 never does; leaked fds became order-dependent
    'unable to open database file')."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()

def connect(path: str | Path | None = None, *, readonly: bool = False,
            timeout: float = BUSY_TIMEOUT_SECONDS, immediate: bool = False) -> sqlite3.Connection:
    """Row-factory connection to ``path`` (default: the fabric DB) with foreign keys on
    and ``timeout`` as the busy wait; ``immediate`` opens a BEGIN IMMEDIATE transaction."""
    if path is None:
        data_home().mkdir(parents=True, exist_ok=True)
        path = db_path()
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=timeout, factory=ClosingConnection)
    else:
        conn = sqlite3.connect(str(path), timeout=timeout, factory=ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    if immediate:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            conn.close()
            raise
    return conn

def row_to_dict(row: sqlite3.Row, json_fields: tuple[str, ...] = ()) -> dict:
    d = dict(row)
    for f in json_fields:
        if d.get(f) is not None:
            d[f] = json.loads(d[f])
    return d

def now_sql() -> str:
    """UTC ``YYYY-MM-DD HH:MM:SS``, the SQL datetime('now') shape."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

def now_iso() -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))
