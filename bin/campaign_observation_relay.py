#!/usr/bin/env python3
"""Durably export the append-only campaign event ledger to Langfuse.

The scheduler never calls this process. It opens campaign state read-only, emits one
committed event through a filesystem-authorized egress socket, and moves a private
cursor only after Langfuse acknowledges the exact stable ingestion id. SQLite remains
the authority; telemetry can lag or replay without changing campaign state.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import stat
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bin.campaign_observation_egress import parse_destination

LEGACY_CURSOR_SCHEMA_VERSION = 1
STATE_SCHEMA_VERSION = 2
HEALTH_SCHEMA_VERSION = 2
STATE_DB_NAME = "observer-state.sqlite3"
MAX_DETAIL_BYTES = 64 * 1024
MAX_ERROR_CHARS = 2048
MAX_PROVENANCE_CHARS = 512
MAX_DEAD_LETTER_REASON_BYTES = 256
DEFAULT_POLL_SECONDS = 5.0
# These triggers defend the observer's private state against bugs and local tamper;
# filesystem identity separation, not SQLite trigger text, is the security boundary.
_OBSERVER_CURSOR_SQL = (
    "CREATE TABLE observer_cursor ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
    "last_event_id INTEGER NOT NULL CHECK(last_event_id>=0))"
)
_DEAD_LETTER_SQL = (
    "CREATE TABLE campaign_observation_dead_letter ("
    "event_id INTEGER PRIMARY KEY CHECK(event_id>0),"
    "error_class TEXT NOT NULL CHECK(length(error_class) BETWEEN 1 AND 64),"
    "reason TEXT NOT NULL CHECK(length(CAST(reason AS BLOB))<=256),"
    "source_sha256 TEXT NOT NULL CHECK(length(source_sha256)=64),"
    "payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64),"
    "timestamp TEXT NOT NULL CHECK(length(timestamp) BETWEEN 20 AND 32))"
)
_DEAD_LETTER_NO_UPDATE_SQL = (
    "CREATE TRIGGER campaign_observation_dead_letter_no_update "
    "BEFORE UPDATE ON campaign_observation_dead_letter BEGIN "
    "SELECT RAISE(ABORT,'campaign observation dead letter is immutable'); END"
)
_DEAD_LETTER_NO_DELETE_SQL = (
    "CREATE TRIGGER campaign_observation_dead_letter_no_delete "
    "BEFORE DELETE ON campaign_observation_dead_letter BEGIN "
    "SELECT RAISE(ABORT,'campaign observation dead letter is immutable'); END"
)
_DEAD_LETTER_NO_REPLACE_SQL = (
    "CREATE TRIGGER campaign_observation_dead_letter_no_replace "
    "BEFORE INSERT ON campaign_observation_dead_letter "
    "WHEN EXISTS(SELECT 1 FROM campaign_observation_dead_letter "
    "WHERE event_id=NEW.event_id) BEGIN SELECT RAISE(ABORT,"
    "'campaign observation dead letter is immutable'); END"
)
_STATE_SCHEMA_OBJECTS = (
    ("table", "observer_cursor", "observer_cursor", _OBSERVER_CURSOR_SQL),
    (
        "table",
        "campaign_observation_dead_letter",
        "campaign_observation_dead_letter",
        _DEAD_LETTER_SQL,
    ),
    (
        "trigger",
        "campaign_observation_dead_letter_no_update",
        "campaign_observation_dead_letter",
        _DEAD_LETTER_NO_UPDATE_SQL,
    ),
    (
        "trigger",
        "campaign_observation_dead_letter_no_delete",
        "campaign_observation_dead_letter",
        _DEAD_LETTER_NO_DELETE_SQL,
    ),
    (
        "trigger",
        "campaign_observation_dead_letter_no_replace",
        "campaign_observation_dead_letter",
        _DEAD_LETTER_NO_REPLACE_SQL,
    ),
)
EVENT_STATUSES = frozenset(
    {
        "queued",
        "generating",
        "judging_models",
        "waiting_human",
        "advancing",
        "dispatching",
        "validating",
        "ready_for_approval",
        "blocked",
        "complete",
        "cancelled",
    }
)
_ID_NAMESPACE = uuid.UUID("89144e46-1fb0-4b03-9c56-af355e3cc0da")


class ObservationError(RuntimeError):
    """The exporter cannot safely advance its cursor."""


class EventValidationError(ObservationError):
    """One committed ledger row is deterministically invalid locally."""

    def __init__(self, error_class: str, reason: str) -> None:
        if (
            not error_class
            or len(error_class) > 64
            or any(ch not in "abcdefghijklmnopqrstuvwxyz-" for ch in error_class)
        ):
            raise ValueError("event validation error class is not stable")
        if len(reason.encode("utf-8")) > MAX_DEAD_LETTER_REASON_BYTES:
            raise ValueError("event validation reason is not bounded")
        self.error_class = error_class
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class LedgerPosition:
    event: dict[str, Any] | None
    latest_event_id: int
    lag: int


@dataclass(frozen=True)
class StateSnapshot:
    cursor: int
    dead_letter_count: int


@dataclass
class ClientHandle:
    langfuse: Any
    http: Any

    def close(self) -> None:
        try:
            shutdown = getattr(self.langfuse, "shutdown", None)
            if callable(shutdown):
                shutdown()
        finally:
            self.http.close()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _event_timestamp(created_at: str) -> tuple[datetime, str]:
    try:
        parsed = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except (TypeError, ValueError) as exc:
        raise ObservationError("campaign event has a malformed UTC timestamp") from exc
    return parsed, parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def stable_event_id(event: dict[str, Any]) -> str:
    return str(
        uuid.uuid5(
            _ID_NAMESPACE,
            f"campaign-automation-event:{int(event['id'])}:{event['trace_id']}",
        )
    )


def stable_observation_id(event: dict[str, Any]) -> str:
    material = (
        f"data-tournaments/campaign-event/{int(event['id'])}/{event['trace_id']}"
    ).encode()
    return hashlib.sha256(material).hexdigest()[:16]


def _bounded_detail(detail_json: str) -> tuple[Any, dict[str, Any]]:
    try:
        detail = json.loads(detail_json)
        encoded = _canonical(detail).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise ObservationError("campaign event detail_json is malformed") from exc
    provenance = {
        "detail_sha256": hashlib.sha256(encoded).hexdigest(),
        "detail_bytes": len(encoded),
    }
    if len(encoded) <= MAX_DETAIL_BYTES:
        return detail, provenance
    return {
        "bounded": True,
        "original_bytes": len(encoded),
        "sha256": provenance["detail_sha256"],
    }, provenance


def _invalid(error_class: str, reason: str) -> EventValidationError:
    return EventValidationError(error_class, reason)


def _validate_event(row: sqlite3.Row) -> dict[str, Any]:
    event = dict(row)
    for field in ("id", "run_id"):
        value = event.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise _invalid("malformed-identity", f"campaign event {field} is malformed")
    campaign_id = event.get("campaign_id")
    if campaign_id is None:
        raise _invalid("dangling-run", "campaign event references a missing run")
    if (
        not isinstance(campaign_id, int)
        or isinstance(campaign_id, bool)
        or campaign_id < 1
    ):
        raise _invalid(
            "malformed-identity", "campaign event campaign_id is malformed"
        )
    trace_id = event.get("trace_id")
    if (
        not isinstance(trace_id, str)
        or len(trace_id) != 32
        or any(ch not in "0123456789abcdef" for ch in trace_id)
    ):
        raise _invalid("malformed-trace-id", "campaign event trace_id is malformed")
    if event.get("status") not in EVENT_STATUSES:
        raise _invalid("malformed-status", "campaign event status is unknown")
    for field in ("actor", "identity_source", "source"):
        value = event.get(field)
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > MAX_PROVENANCE_CHARS
            or "\x00" in value
        ):
            raise _invalid(
                "malformed-provenance", f"campaign event {field} is malformed"
            )
    try:
        _event_timestamp(event.get("created_at"))
    except ObservationError as exc:
        raise _invalid("malformed-timestamp", str(exc)) from exc
    if not isinstance(event.get("detail_json"), str):
        raise _invalid("malformed-detail", "campaign event detail_json is malformed")
    try:
        _bounded_detail(event["detail_json"])
    except ObservationError as exc:
        raise _invalid("malformed-detail", str(exc)) from exc
    return event


def read_raw_position(db_path: Path, cursor: int) -> LedgerPosition:
    """Read the next committed event without obtaining write capability."""
    if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < 0:
        raise ObservationError("campaign observation cursor cannot be negative")
    uri = f"file:{db_path.resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("BEGIN")
        latest = int(
            conn.execute(
                "SELECT COALESCE(MAX(id),0) FROM campaign_automation_event"
            ).fetchone()[0]
        )
        if cursor > latest:
            raise ObservationError(
                f"campaign observation cursor {cursor} is ahead of ledger {latest}"
            )
        lag = int(
            conn.execute(
                "SELECT COUNT(*) FROM campaign_automation_event WHERE id > ?", (cursor,)
            ).fetchone()[0]
        )
        row = conn.execute(
            "SELECT e.id,e.run_id,r.campaign_id,e.status,e.actor,e.identity_source,"
            "e.source,e.detail_json,e.trace_id,e.created_at "
            "FROM campaign_automation_event e "
            "LEFT JOIN campaign_automation_run r ON r.id=e.run_id "
            "WHERE e.id > ? ORDER BY e.id LIMIT 1",
            (cursor,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ObservationError(f"campaign ledger read failed: {type(exc).__name__}") from exc
    finally:
        if "conn" in locals():
            conn.close()
    return LedgerPosition(
        event=dict(row) if row is not None else None,
        latest_event_id=latest,
        lag=lag,
    )


def read_position(db_path: Path, cursor: int) -> LedgerPosition:
    """Compatibility API returning a locally validated ledger position."""
    position = read_raw_position(db_path, cursor)
    return LedgerPosition(
        event=_validate_event(position.event) if position.event is not None else None,
        latest_event_id=position.latest_event_id,
        lag=position.lag,
    )


def build_ingestion_event(event: dict[str, Any]):
    """Build one explicit, idempotent Langfuse ingestion envelope."""
    from langfuse.api.commons.types.observation_level import ObservationLevel
    from langfuse.api.ingestion.types.create_event_body import CreateEventBody
    from langfuse.api.ingestion.types.ingestion_event import IngestionEvent_EventCreate

    detail, detail_provenance = _bounded_detail(event["detail_json"])
    started_at, timestamp = _event_timestamp(event["created_at"])
    level = ObservationLevel.ERROR if event["status"] == "blocked" else ObservationLevel.DEFAULT
    return IngestionEvent_EventCreate(
        id=stable_event_id(event),
        timestamp=timestamp,
        metadata={
            "producer": "data-tournaments-campaign-ledger-v1",
            "campaign_automation_event_id": int(event["id"]),
            **detail_provenance,
        },
        body=CreateEventBody(
            id=stable_observation_id(event),
            trace_id=event["trace_id"],
            name=f"campaign.{event['status']}",
            start_time=started_at,
            level=level,
            status_message=(
                str(detail.get("error", ""))[:MAX_ERROR_CHARS]
                if isinstance(detail, dict) and detail.get("error")
                else None
            ),
            input={"run_id": int(event["run_id"]), "campaign_id": int(event["campaign_id"])},
            output=detail,
            metadata={
                "campaign_automation_event_id": int(event["id"]),
                "actor": event["actor"],
                "identity_source": event["identity_source"],
                "source": event["source"],
                "created_at": timestamp,
                **detail_provenance,
            },
            environment=os.environ.get("LANGFUSE_TRACING_ENVIRONMENT", "production"),
            version="campaign-ledger-v1",
        ),
    )


def _validated_origin(host: str, destination: str) -> str:
    try:
        parsed = urlsplit(host)
        effective_port = parsed.port or 443
    except ValueError as exc:
        raise ObservationError("LANGFUSE_HOST is not a valid HTTPS origin") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or effective_port != 443
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ObservationError("LANGFUSE_HOST must be an HTTPS origin on port 443")
    try:
        expected = parse_destination(destination)
    except ValueError as exc:
        raise ObservationError("observation egress destination is malformed") from exc
    if parsed.hostname.lower() != expected.host or effective_port != expected.port:
        raise ObservationError("LANGFUSE_HOST does not match observation egress destination")
    return f"https://{expected.host}"


def make_client() -> ClientHandle:
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    host = os.environ.get("LANGFUSE_HOST", "").strip()
    destination = os.environ.get("CAMPAIGN_OBSERVATION_EGRESS_DESTINATION", "").strip()
    socket_path = os.environ.get("CAMPAIGN_OBSERVATION_EGRESS_SOCKET", "").strip()
    if not public_key or not secret_key or not host or not destination or not socket_path:
        raise ObservationError("Langfuse observation exporter is not configured")
    host = _validated_origin(host, destination)

    import httpx
    from langfuse import Langfuse

    http_client = httpx.Client(
        transport=httpx.HTTPTransport(uds=socket_path), timeout=15
    )
    langfuse = Langfuse(
        public_key=public_key,
        secret_key=secret_key,
        host=host,
        timeout=15,
        httpx_client=http_client,
        tracing_enabled=False,
    )
    return ClientHandle(langfuse=langfuse, http=http_client)


def deliver_event(event: dict[str, Any], client: Any) -> str:
    envelope = build_ingestion_event(event)
    envelope_id = stable_event_id(event)
    langfuse = client.langfuse if isinstance(client, ClientHandle) else client
    try:
        response = langfuse.api.ingestion.batch(
            batch=[envelope],
            metadata={"sdkIntegration": "data-tournaments-campaign-ledger-v1"},
        )
    except Exception as exc:
        raise ObservationError(f"Langfuse delivery failed: {type(exc).__name__}") from exc
    successes = list(getattr(response, "successes", ()))
    errors = list(getattr(response, "errors", ()))
    acknowledged = [
        result
        for result in successes
        if getattr(result, "id", None) == envelope_id
        and 200 <= int(getattr(result, "status", 0)) < 300
    ]
    if errors or len(successes) != 1 or len(acknowledged) != 1:
        raise ObservationError(
            f"Langfuse did not acknowledge campaign event {int(event['id'])}"
        )
    return envelope_id


def _stable_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        info.st_mtime_ns,
    )


def _read_legacy_cursor(path: Path) -> int:
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise ObservationError("campaign observation cursor is unreadable") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 1024:
            raise ObservationError("campaign observation cursor is unreadable")
        raw = bytearray()
        remaining = before.st_size
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                raise ObservationError("campaign observation cursor is unreadable")
            raw.extend(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1) or _stable_identity(before) != _stable_identity(os.fstat(fd)):
            raise ObservationError("campaign observation cursor changed while reading")
    finally:
        os.close(fd)
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ObservationError("campaign observation cursor is unreadable") from exc
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "last_event_id"}:
        raise ObservationError("campaign observation cursor fields are malformed")
    cursor = payload["last_event_id"]
    if (
        payload["schema_version"] != LEGACY_CURSOR_SCHEMA_VERSION
        or not isinstance(cursor, int)
        or isinstance(cursor, bool)
        or cursor < 0
    ):
        raise ObservationError("campaign observation cursor is malformed")
    return cursor


def _prepare_state_db(state_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        info = os.lstat(state_dir)
    except OSError as exc:
        raise ObservationError("campaign observation state directory is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ObservationError("campaign observation state directory is unsafe")
    db_path = state_dir / STATE_DB_NAME
    try:
        fd = os.open(
            db_path,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise ObservationError("campaign observation state database is unavailable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ObservationError("campaign observation state database is unsafe")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return db_path


def _verify_state_schema(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    actual = tuple(tuple(row) for row in rows)
    expected = tuple(sorted(_STATE_SCHEMA_OBJECTS, key=lambda row: (row[0], row[1])))
    if actual != expected:
        raise ObservationError("campaign observation state schema is malformed")


def _initialize_state(conn: sqlite3.Connection, state_dir: Path) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version not in (0, STATE_SCHEMA_VERSION):
        raise ObservationError("campaign observation state schema is unsupported")
    legacy_cursor = (
        _read_legacy_cursor(state_dir / "cursor.json") if version == 0 else None
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        if version == 0:
            existing = conn.execute(
                "SELECT COUNT(*) FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            ).fetchone()[0]
            if existing:
                raise ObservationError("campaign observation state schema is malformed")
            for _kind, _name, _table, sql in _STATE_SCHEMA_OBJECTS:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO observer_cursor(singleton,last_event_id) VALUES (1,?)",
                (legacy_cursor,),
            )
            conn.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION}")
        _verify_state_schema(conn)
        row = conn.execute(
            "SELECT last_event_id FROM observer_cursor WHERE singleton=1"
        ).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM observer_cursor").fetchone()[0]
        if row is None or count != 1:
            raise ObservationError("campaign observation state cursor is malformed")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def _state_connection(state_dir: Path):
    db_path = _prepare_state_db(state_dir)
    try:
        conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.execute("PRAGMA foreign_keys = ON")
        _initialize_state(conn, state_dir)
        yield conn
    except sqlite3.Error as exc:
        raise ObservationError(
            f"campaign observation state database failed: {type(exc).__name__}"
        ) from exc
    finally:
        if "conn" in locals():
            conn.close()


def _state_snapshot_conn(conn: sqlite3.Connection) -> StateSnapshot:
    cursor = conn.execute(
        "SELECT last_event_id FROM observer_cursor WHERE singleton=1"
    ).fetchone()
    if cursor is None:
        raise ObservationError("campaign observation state cursor is missing")
    dead_letter_count = int(
        conn.execute("SELECT COUNT(*) FROM campaign_observation_dead_letter").fetchone()[0]
    )
    return StateSnapshot(
        cursor=int(cursor[0]), dead_letter_count=dead_letter_count
    )


def read_state(state_dir: Path) -> StateSnapshot:
    with _state_connection(state_dir) as conn:
        return _state_snapshot_conn(conn)


def read_cursor(path: Path) -> int:
    """Compatibility reader: prefer migrated SQLite state when it exists."""
    try:
        os.lstat(path.parent / STATE_DB_NAME)
    except FileNotFoundError:
        return _read_legacy_cursor(path)
    except OSError as exc:
        raise ObservationError("campaign observation state database is unavailable") from exc
    return read_state(path.parent).cursor


def _advance_state_cursor(
    state_dir: Path, previous: int, event_id: int
) -> StateSnapshot:
    if event_id <= previous:
        raise ObservationError("campaign observation cursor must advance monotonically")
    with _state_connection(state_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE observer_cursor SET last_event_id=? "
                "WHERE singleton=1 AND last_event_id=?",
                (event_id, previous),
            ).rowcount
            if changed != 1:
                raise ObservationError("campaign observation cursor changed while locked")
            snapshot = _state_snapshot_conn(conn)
            conn.commit()
            return snapshot
        except Exception:
            conn.rollback()
            raise


def _raw_digest(value: Any) -> str:
    if isinstance(value, bytes):
        encoded = value
    elif isinstance(value, str):
        encoded = value.encode("utf-8", "surrogatepass")
    else:
        encoded = _canonical(value).encode("utf-8", "surrogatepass")
    return hashlib.sha256(encoded).hexdigest()


def _dead_letter_record(
    event: dict[str, Any], exc: EventValidationError
) -> dict[str, Any]:
    event_id = event.get("id")
    if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id < 1:
        raise ObservationError("campaign poison event has no advanceable id")
    return {
        "event_id": event_id,
        "error_class": exc.error_class,
        "reason": exc.reason,
        "source_sha256": _raw_digest(event.get("source")),
        "payload_sha256": _raw_digest(event.get("detail_json")),
        "timestamp": _utc_now(),
    }


def _dead_letter_and_advance(
    state_dir: Path,
    previous: int,
    event: dict[str, Any],
    exc: EventValidationError,
) -> StateSnapshot:
    record = _dead_letter_record(event, exc)
    event_id = int(record["event_id"])
    if event_id <= previous:
        raise ObservationError("campaign observation cursor must advance monotonically")
    with _state_connection(state_dir) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = int(
                conn.execute(
                    "SELECT last_event_id FROM observer_cursor WHERE singleton=1"
                ).fetchone()[0]
            )
            if current == event_id:
                existing = conn.execute(
                    "SELECT error_class,reason,source_sha256,payload_sha256 "
                    "FROM campaign_observation_dead_letter WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                expected = tuple(
                    record[field]
                    for field in (
                        "error_class",
                        "reason",
                        "source_sha256",
                        "payload_sha256",
                    )
                )
                if existing is None or tuple(existing) != expected:
                    raise ObservationError(
                        "campaign observation dead-letter replay is inconsistent"
                    )
                conn.commit()
                return _state_snapshot_conn(conn)
            if current != previous:
                raise ObservationError("campaign observation cursor changed while locked")
            conn.execute(
                "INSERT INTO campaign_observation_dead_letter("
                "event_id,error_class,reason,source_sha256,payload_sha256,timestamp) "
                "VALUES (?,?,?,?,?,?)",
                tuple(record.values()),
            )
            changed = conn.execute(
                "UPDATE observer_cursor SET last_event_id=? "
                "WHERE singleton=1 AND last_event_id=?",
                (event_id, previous),
            ).rowcount
            if changed != 1:
                raise ObservationError("campaign observation cursor changed while locked")
            snapshot = _state_snapshot_conn(conn)
            conn.commit()
            return snapshot
        except Exception:
            conn.rollback()
            raise


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.new")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_canonical(payload) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def cursor_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = state_dir / "cursor.lock"
    fd = os.open(
        lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def write_cursor(path: Path, previous: int, event_id: int) -> None:
    try:
        os.lstat(path.parent / STATE_DB_NAME)
    except FileNotFoundError:
        current = _read_legacy_cursor(path)
    else:
        _advance_state_cursor(path.parent, previous, event_id)
        return
    if current != previous:
        raise ObservationError("campaign observation cursor changed while locked")
    if event_id <= previous:
        raise ObservationError("campaign observation cursor must advance monotonically")
    _atomic_json(
        path,
        {"schema_version": LEGACY_CURSOR_SCHEMA_VERSION, "last_event_id": event_id},
    )


def write_health(path: Path, **fields: Any) -> None:
    payload = {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "last_error": "",
        "checked_at": _utc_now(),
        **fields,
    }
    payload["last_error"] = str(payload["last_error"])[:MAX_ERROR_CHARS]
    _atomic_json(path, payload)


class Tailer:
    def __init__(
        self,
        *,
        db_path: Path,
        state_dir: Path,
        client_factory: Callable[[], Any] = make_client,
    ) -> None:
        self.db_path = db_path
        self.state_dir = state_dir
        self.cursor_path = state_dir / "cursor.json"
        self.health_path = state_dir / "health.json"
        self.client_factory = client_factory
        self.client: Any | None = None
        self.consecutive_errors = 0
        self.last_success_at: str | None = None

    def _client(self) -> Any:
        if self.client is None:
            self.client = self.client_factory()
        return self.client

    def close(self) -> None:
        if self.client is not None:
            close = getattr(self.client, "close", None)
            if callable(close):
                close()
            self.client = None

    def step(self) -> bool:
        with cursor_lock(self.state_dir):
            state = read_state(self.state_dir)
            cursor = state.cursor
            position = read_raw_position(self.db_path, cursor)
            if position.event is None:
                self.consecutive_errors = 0
                write_health(
                    self.health_path,
                    state="healthy",
                    cursor=cursor,
                    latest_event_id=position.latest_event_id,
                    lag=0,
                    dead_letter_count=state.dead_letter_count,
                    consecutive_errors=0,
                    last_success_at=self.last_success_at,
                )
                return False
            raw_event = position.event
            try:
                event = _validate_event(raw_event)
            except EventValidationError as exc:
                state = _dead_letter_and_advance(
                    self.state_dir, cursor, raw_event, exc
                )
                event_id = state.cursor
                self.consecutive_errors = 0
                write_health(
                    self.health_path,
                    state="degraded",
                    cursor=event_id,
                    latest_event_id=position.latest_event_id,
                    lag=position.lag - 1,
                    dead_letter_count=state.dead_letter_count,
                    consecutive_errors=0,
                    last_success_at=self.last_success_at,
                    last_error=f"{exc.error_class}: {exc.reason}",
                )
                return True
            event_id = int(event["id"])
            deliver_event(event, self._client())
            state = _advance_state_cursor(self.state_dir, cursor, event_id)
            self.last_success_at = _utc_now()
            self.consecutive_errors = 0
            write_health(
                self.health_path,
                state="healthy" if position.lag == 1 else "catching_up",
                cursor=event_id,
                latest_event_id=position.latest_event_id,
                lag=position.lag - 1,
                dead_letter_count=state.dead_letter_count,
                consecutive_errors=0,
                last_success_at=self.last_success_at,
            )
            return True

    def record_failure(self, exc: BaseException) -> None:
        self.consecutive_errors += 1
        with cursor_lock(self.state_dir):
            cursor = latest = lag = 0
            dead_letter_count = 0
            try:
                state = read_state(self.state_dir)
                cursor = state.cursor
                dead_letter_count = state.dead_letter_count
                position = read_raw_position(self.db_path, cursor)
                latest, lag = position.latest_event_id, position.lag
            except Exception:  # noqa: BLE001, S110
                pass
            write_health(
                self.health_path,
                state="degraded",
                cursor=cursor,
                latest_event_id=latest,
                lag=lag,
                dead_letter_count=dead_letter_count,
                consecutive_errors=self.consecutive_errors,
                last_success_at=self.last_success_at,
                last_error=f"{type(exc).__name__}: {exc}",
            )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    default_home = Path(os.environ.get("DATA_TOURNAMENTS_HOME", "/tmp/data-tournaments"))
    parser.add_argument("--db", type=Path, default=default_home / "judgements.db")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(
            os.environ.get(
                "CAMPAIGN_OBSERVATION_STATE_DIR", "/var/lib/data-tournaments-observer"
            )
        ),
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=float(os.environ.get("CAMPAIGN_OBSERVATION_POLL_SECONDS", DEFAULT_POLL_SECONDS)),
    )
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    if not 0.1 <= args.poll_seconds <= 300:
        parser.error("--poll-seconds must be between 0.1 and 300")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    tailer = Tailer(db_path=args.db, state_dir=args.state_dir)
    try:
        if args.once:
            try:
                tailer.step()
            except Exception as exc:  # noqa: BLE001 - CLI reports a bounded failure
                tailer.record_failure(exc)
                print(
                    f"campaign observation exporter: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                return 1
            return 0
        stopping = False

        def stop(_signum, _frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        while not stopping:
            try:
                if tailer.step():
                    continue
            except Exception as exc:  # noqa: BLE001 - stable ids make retries safe
                tailer.record_failure(exc)
                print(
                    f"campaign observation exporter: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(args.poll_seconds)
        return 0
    finally:
        tailer.close()


if __name__ == "__main__":
    raise SystemExit(main())
