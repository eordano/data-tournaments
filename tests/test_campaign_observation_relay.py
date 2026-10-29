"""Durable campaign observation export preserves the SQLite authority."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from bin import campaign_observation_relay as relay


def _ledger(path: Path, count: int = 2) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE campaign_automation_run (
              id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL
            );
            CREATE TABLE campaign_automation_event (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL,
              status TEXT NOT NULL,
              actor TEXT NOT NULL,
              identity_source TEXT NOT NULL,
              source TEXT NOT NULL,
              detail_json TEXT NOT NULL,
              trace_id TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            INSERT INTO campaign_automation_run(id,campaign_id) VALUES (7,9);
            """
        )
        for event_id in range(1, count + 1):
            conn.execute(
                "INSERT INTO campaign_automation_event"
                "(run_id,status,actor,identity_source,source,detail_json,trace_id,created_at) "
                "VALUES (7,?,?,?,?,?,?,?)",
                (
                    "blocked" if event_id == 2 else "validating",
                    "saturn-campaign-worker",
                    "systemd:data-tournaments-campaign-worker",
                    "worker:campaign-automation:7",
                    json.dumps({"validation_id": event_id, "error": "gate failed"}),
                    "a" * 32,
                    f"2026-09-09 12:00:0{event_id}",
                ),
            )


class _Client:
    def __init__(self, outcome="success"):
        self.batches = []
        self.outcome = outcome
        self.closed = 0
        self.api = SimpleNamespace(ingestion=SimpleNamespace(batch=self.batch))

    def batch(self, **kwargs):
        self.batches.append(kwargs)
        event_id = kwargs["batch"][0].id
        if self.outcome == "transport-error":
            raise TimeoutError("transport unavailable")
        if self.outcome == "success":
            return SimpleNamespace(
                successes=[SimpleNamespace(id=event_id, status=201)], errors=[]
            )
        if self.outcome == "wrong-id":
            return SimpleNamespace(
                successes=[SimpleNamespace(id="other", status=201)], errors=[]
            )
        return SimpleNamespace(
            successes=[], errors=[SimpleNamespace(id=event_id, status=400)]
        )

    def close(self):
        self.closed += 1


def _dead_letters(state: Path) -> list[sqlite3.Row]:
    with sqlite3.connect(state / relay.STATE_DB_NAME) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT event_id,error_class,reason,source_sha256,payload_sha256,timestamp "
            "FROM campaign_observation_dead_letter ORDER BY event_id"
        ).fetchall()


def _state(state: Path) -> relay.StateSnapshot:
    return relay.read_state(state)


def test_tailer_replays_in_order_and_advances_only_after_exact_ack(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db)
    client = _Client()
    tailer = relay.Tailer(db_path=db, state_dir=state, client_factory=lambda: client)
    assert tailer.step() is True
    assert relay.read_cursor(state / "cursor.json") == 1
    first_id = client.batches[0]["batch"][0].id
    assert first_id == relay.stable_event_id(relay.read_position(db, 0).event)
    health = json.loads((state / "health.json").read_text())
    assert (health["state"], health["lag"], health["cursor"]) == (
        "catching_up", 1, 1
    )
    assert tailer.step() is True
    assert relay.read_cursor(state / "cursor.json") == 2
    assert client.batches[1]["batch"][0].id != first_id
    assert tailer.step() is False
    assert tailer.client is client
    tailer.close()
    assert client.closed == 1


@pytest.mark.parametrize("outcome", ["error", "wrong-id"])
def test_rejection_or_ambiguous_ack_never_advances_cursor(tmp_path, outcome):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    tailer = relay.Tailer(
        db_path=db, state_dir=state, client_factory=lambda: _Client(outcome)
    )
    with pytest.raises(relay.ObservationError, match="did not acknowledge"):
        tailer.step()
    assert relay.read_cursor(state / "cursor.json") == 0
    assert _state(state).dead_letter_count == 0
    assert _dead_letters(state) == []
    tailer.record_failure(relay.ObservationError("upstream refused"))
    health = json.loads((state / "health.json").read_text())
    assert (health["state"], health["lag"], health["consecutive_errors"]) == (
        "degraded", 1, 1
    )


def test_restart_redelivers_same_id_then_advances_once(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    failed, succeeded = _Client("wrong-id"), _Client()
    with pytest.raises(relay.ObservationError):
        relay.Tailer(db_path=db, state_dir=state, client_factory=lambda: failed).step()
    assert relay.Tailer(
        db_path=db, state_dir=state, client_factory=lambda: succeeded
    ).step()
    assert failed.batches[0]["batch"][0].id == succeeded.batches[0]["batch"][0].id
    assert relay.read_cursor(state / "cursor.json") == 1


def test_transport_failure_retries_same_id_without_dead_letter(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    failed, succeeded = _Client("transport-error"), _Client()
    with pytest.raises(relay.ObservationError, match="TimeoutError"):
        relay.Tailer(
            db_path=db, state_dir=state, client_factory=lambda: failed
        ).step()
    assert _state(state) == relay.StateSnapshot(cursor=0, dead_letter_count=0)
    assert _dead_letters(state) == []
    assert relay.Tailer(
        db_path=db, state_dir=state, client_factory=lambda: succeeded
    ).step()
    assert failed.batches[0]["batch"][0].id == succeeded.batches[0]["batch"][0].id
    assert _state(state) == relay.StateSnapshot(cursor=1, dead_letter_count=0)


def test_malformed_event_is_quarantined_then_next_valid_event_is_delivered(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=2)
    secret = "raw-secret-must-not-survive"
    malformed_payload = f'{{"credential":"{secret}"'
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET detail_json=? WHERE id=1",
            (malformed_payload,),
        )
    client = _Client()
    factories = 0

    def client_factory():
        nonlocal factories
        factories += 1
        return client

    first = relay.Tailer(db_path=db, state_dir=state, client_factory=client_factory)
    assert first.step() is True
    assert factories == 0
    assert _state(state) == relay.StateSnapshot(cursor=1, dead_letter_count=1)
    rows = _dead_letters(state)
    assert len(rows) == 1
    assert rows[0]["error_class"] == "malformed-detail"
    assert rows[0]["source_sha256"] == hashlib.sha256(
        b"worker:campaign-automation:7"
    ).hexdigest()
    assert rows[0]["payload_sha256"] == hashlib.sha256(
        malformed_payload.encode()
    ).hexdigest()
    health = json.loads((state / "health.json").read_text())
    assert (health["cursor"], health["dead_letter_count"]) == (1, 1)

    restarted = relay.Tailer(
        db_path=db, state_dir=state, client_factory=client_factory
    )
    assert restarted.step() is True
    assert factories == 1
    assert _state(state) == relay.StateSnapshot(cursor=2, dead_letter_count=1)
    assert len(client.batches) == 1


@pytest.mark.parametrize(
    ("payload", "raw_secret"),
    [
        (
            "[" * 10_000 + '"deep-parser-secret"' + "]" * 10_000,
            b"deep-parser-secret",
        ),
        ("1" * 10_000, b"1" * 128),
        ('"\\ud800surrogate-parser-secret"', b"surrogate-parser-secret"),
    ],
    ids=("deep-recursion", "huge-integer", "lone-surrogate"),
)
def test_deterministic_parse_failure_is_quarantined_then_valid_event_delivers(
    tmp_path, payload, raw_secret
):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=2)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET detail_json=? WHERE id=1",
            (payload,),
        )
    client = _Client()
    tailer = relay.Tailer(db_path=db, state_dir=state, client_factory=lambda: client)
    assert tailer.step() is True
    assert _state(state) == relay.StateSnapshot(cursor=1, dead_letter_count=1)
    row = _dead_letters(state)[0]
    assert row["error_class"] == "malformed-detail"
    assert row["payload_sha256"] == hashlib.sha256(payload.encode()).hexdigest()
    private_projection = (state / relay.STATE_DB_NAME).read_bytes() + (
        state / "health.json"
    ).read_bytes()
    assert raw_secret not in private_projection
    assert tailer.step() is True
    assert _state(state) == relay.StateSnapshot(cursor=2, dead_letter_count=1)
    assert len(client.batches) == 1


def test_resource_exhaustion_is_not_misclassified_as_row_poison(
    tmp_path, monkeypatch
):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)

    def exhaust(_value):
        raise MemoryError("simulated resource exhaustion")

    monkeypatch.setattr(relay.json, "loads", exhaust)
    tailer = relay.Tailer(db_path=db, state_dir=state, client_factory=object)
    with pytest.raises(MemoryError, match="resource exhaustion"):
        tailer.step()
    assert _state(state) == relay.StateSnapshot(cursor=0, dead_letter_count=0)
    assert _dead_letters(state) == []


def test_concurrent_tailers_serialize_entire_delivery_transition(tmp_path, monkeypatch):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db)
    started, release, delivered = threading.Event(), threading.Event(), []

    def delivery(event, _client):
        delivered.append(event["id"])
        if event["id"] == 1:
            started.set()
            assert release.wait(2)

    monkeypatch.setattr(relay, "deliver_event", delivery)
    tailers = [relay.Tailer(db_path=db, state_dir=state, client_factory=object) for _ in range(2)]
    threads = [threading.Thread(target=item.step) for item in tailers]
    threads[0].start()
    assert started.wait(2)
    threads[1].start()
    assert delivered == [1]
    release.set()
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()
    assert delivered == [1, 2]
    assert relay.read_cursor(state / "cursor.json") == 2


def test_envelope_carries_immutable_provenance_and_timestamp(tmp_path):
    db = tmp_path / "judgements.db"
    _ledger(db)
    event = relay.read_position(db, 1).event
    envelope = relay.build_ingestion_event(event)
    assert envelope.id == relay.stable_event_id(event)
    assert envelope.timestamp == "2026-09-09T12:00:02Z"
    assert envelope.body.id == relay.stable_observation_id(event)
    assert envelope.body.trace_id == "a" * 32
    assert envelope.body.name == "campaign.blocked"
    assert envelope.body.input == {"run_id": 7, "campaign_id": 9}
    assert envelope.body.metadata["actor"] == "saturn-campaign-worker"
    assert envelope.body.metadata["identity_source"] == "systemd:data-tournaments-campaign-worker"
    assert envelope.body.metadata["source"] == "worker:campaign-automation:7"
    assert len(envelope.body.metadata["detail_sha256"]) == 64
    assert envelope.body.status_message == "gate failed"


def test_large_detail_is_hashed_and_bounded_without_losing_provenance(tmp_path):
    db = tmp_path / "judgements.db"
    _ledger(db, count=1)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET detail_json=? WHERE id=1",
            (json.dumps({"output": "x" * (relay.MAX_DETAIL_BYTES + 100)}),),
        )
    envelope = relay.build_ingestion_event(relay.read_position(db, 0).event)
    assert envelope.body.output["bounded"] is True
    assert envelope.body.output["sha256"] == envelope.body.metadata["detail_sha256"]


@pytest.mark.parametrize(
    ("column", "value", "error"),
    [
        ("status", "invented", "status is unknown"),
        ("actor", "x" * 513, "actor is malformed"),
        ("identity_source", "x" * 513, "identity_source is malformed"),
        ("source", "x" * 513, "source is malformed"),
    ],
)
def test_corrupt_unbounded_provenance_refuses(tmp_path, column, value, error):
    db = tmp_path / "judgements.db"
    _ledger(db, count=1)
    with sqlite3.connect(db) as conn:
        conn.execute(f"UPDATE campaign_automation_event SET {column}=?", (value,))
    with pytest.raises(relay.ObservationError, match=error):
        relay.read_position(db, 0)


@pytest.mark.parametrize(
    ("case", "error_class"),
    [
        ("dangling-run", "dangling-run"),
        ("status", "malformed-status"),
        ("detail", "malformed-detail"),
        ("provenance", "malformed-provenance"),
    ],
)
def test_only_deterministic_row_validation_is_dead_lettered(
    tmp_path, case, error_class
):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    with sqlite3.connect(db) as conn:
        if case == "dangling-run":
            conn.execute("DELETE FROM campaign_automation_run WHERE id=7")
        elif case == "status":
            conn.execute(
                "UPDATE campaign_automation_event SET status='invented' WHERE id=1"
            )
        elif case == "detail":
            conn.execute(
                "UPDATE campaign_automation_event SET detail_json='{' WHERE id=1"
            )
        else:
            conn.execute(
                "UPDATE campaign_automation_event SET identity_source='' WHERE id=1"
            )
    tailer = relay.Tailer(
        db_path=db,
        state_dir=state,
        client_factory=lambda: pytest.fail("poison event reached Langfuse client"),
    )
    assert tailer.step() is True
    assert _state(state) == relay.StateSnapshot(cursor=1, dead_letter_count=1)
    assert _dead_letters(state)[0]["error_class"] == error_class


def test_client_configuration_failure_retries_without_dead_letter(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)

    def unavailable():
        raise relay.ObservationError("Langfuse observation exporter is not configured")

    tailer = relay.Tailer(db_path=db, state_dir=state, client_factory=unavailable)
    with pytest.raises(relay.ObservationError, match="not configured"):
        tailer.step()
    assert _state(state) == relay.StateSnapshot(cursor=0, dead_letter_count=0)
    assert _dead_letters(state) == []


def test_dead_letter_transaction_rolls_back_and_replay_is_idempotent(
    tmp_path, monkeypatch
):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET detail_json='{' WHERE id=1"
        )
    assert _state(state) == relay.StateSnapshot(cursor=0, dead_letter_count=0)
    production_connection = relay._state_connection

    @contextmanager
    def failing_connection(state_dir):
        with production_connection(state_dir) as conn:
            class FailCursorUpdate:
                def execute(self, sql, parameters=()):
                    if sql.startswith("UPDATE observer_cursor SET last_event_id"):
                        raise sqlite3.IntegrityError("simulated crash boundary")
                    return conn.execute(sql, parameters)

                def __getattr__(self, name):
                    return getattr(conn, name)

            yield FailCursorUpdate()

    monkeypatch.setattr(relay, "_state_connection", failing_connection)
    tailer = relay.Tailer(db_path=db, state_dir=state, client_factory=object)
    with pytest.raises(relay.ObservationError, match="state database failed"):
        tailer.step()
    assert _state(state) == relay.StateSnapshot(cursor=0, dead_letter_count=0)
    monkeypatch.setattr(relay, "_state_connection", production_connection)

    assert relay.Tailer(
        db_path=db, state_dir=state, client_factory=object
    ).step()
    assert _state(state) == relay.StateSnapshot(cursor=1, dead_letter_count=1)
    raw = relay.read_raw_position(db, 0).event
    with pytest.raises(relay.EventValidationError) as raised:
        relay._validate_event(raw)
    assert relay._dead_letter_and_advance(
        state, 0, raw, raised.value
    ) == relay.StateSnapshot(cursor=1, dead_letter_count=1)
    assert len(_dead_letters(state)) == 1


def test_legacy_cursor_migration_is_safe_and_idempotent(tmp_path):
    state = tmp_path / "observer"
    legacy = state / "cursor.json"
    relay.write_cursor(legacy, 0, 7)
    assert relay.read_state(state) == relay.StateSnapshot(
        cursor=7, dead_letter_count=0
    )
    legacy.write_text("not-json-and-no-longer-authoritative", encoding="utf-8")
    assert relay.read_state(state) == relay.StateSnapshot(
        cursor=7, dead_letter_count=0
    )

    unsafe_state = tmp_path / "unsafe-observer"
    unsafe_state.mkdir()
    victim = tmp_path / "victim.json"
    victim.write_text('{"schema_version":1,"last_event_id":99}', encoding="utf-8")
    (unsafe_state / "cursor.json").symlink_to(victim)
    with pytest.raises(relay.ObservationError, match="cursor is unreadable"):
        relay.read_state(unsafe_state)


def test_dead_letter_never_persists_or_reports_raw_secret(
    tmp_path, capsys, caplog
):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    secret = "sk-super-sensitive-observation-value"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET source=?,detail_json=? WHERE id=1",
            ("x" * relay.MAX_PROVENANCE_CHARS + secret, f'{{"secret":"{secret}"'),
        )
    assert relay.Tailer(
        db_path=db, state_dir=state, client_factory=object
    ).step()
    captured = capsys.readouterr()
    rendered = b"\n".join(
        [
            (state / relay.STATE_DB_NAME).read_bytes(),
            (state / "health.json").read_bytes(),
            captured.out.encode(),
            captured.err.encode(),
            caplog.text.encode(),
        ]
    )
    assert secret.encode() not in rendered
    row = _dead_letters(state)[0]
    assert set(row.keys()) == {
        "event_id",
        "error_class",
        "reason",
        "source_sha256",
        "payload_sha256",
        "timestamp",
    }


def test_dead_letter_rows_refuse_update_and_delete(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET status='invented' WHERE id=1"
        )
    assert relay.Tailer(
        db_path=db, state_dir=state, client_factory=object
    ).step()
    with sqlite3.connect(state / relay.STATE_DB_NAME) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE campaign_observation_dead_letter SET reason='forged' "
                "WHERE event_id=1"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "DELETE FROM campaign_observation_dead_letter WHERE event_id=1"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "INSERT OR REPLACE INTO campaign_observation_dead_letter("
                "event_id,error_class,reason,source_sha256,payload_sha256,timestamp) "
                "SELECT event_id,'forged',reason,source_sha256,payload_sha256,timestamp "
                "FROM campaign_observation_dead_letter WHERE event_id=1"
            )
    assert len(_dead_letters(state)) == 1


def test_state_schema_refuses_noop_immutability_trigger(tmp_path):
    state = tmp_path / "observer"
    assert relay.read_state(state) == relay.StateSnapshot(
        cursor=0, dead_letter_count=0
    )
    with sqlite3.connect(state / relay.STATE_DB_NAME) as conn:
        conn.execute("DROP TRIGGER campaign_observation_dead_letter_no_update")
        conn.execute(
            "CREATE TRIGGER campaign_observation_dead_letter_no_update "
            "BEFORE UPDATE ON campaign_observation_dead_letter BEGIN SELECT 1; END"
        )
    with pytest.raises(relay.ObservationError, match="state schema is malformed"):
        relay.read_state(state)


def test_state_schema_refuses_spoofed_table_shape(tmp_path):
    state = tmp_path / "observer"
    assert relay.read_state(state) == relay.StateSnapshot(
        cursor=0, dead_letter_count=0
    )
    with sqlite3.connect(state / relay.STATE_DB_NAME) as conn:
        conn.executescript(
            """
            DROP TABLE observer_cursor;
            CREATE TABLE observer_cursor (
              singleton INTEGER PRIMARY KEY,
              last_event_id INTEGER NOT NULL
            );
            INSERT INTO observer_cursor(singleton,last_event_id) VALUES(1,0);
            """
        )
    with pytest.raises(relay.ObservationError, match="state schema is malformed"):
        relay.read_state(state)


def test_cursor_refuses_corruption_position_ahead_and_stale_cas(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    relay.write_cursor(state / "cursor.json", 0, 1)
    with pytest.raises(relay.ObservationError, match="changed while locked"):
        relay.write_cursor(state / "cursor.json", 0, 2)
    (state / "cursor.json").write_text('{"last_event_id":999}\n')
    with pytest.raises(relay.ObservationError, match="fields are malformed"):
        relay.read_cursor(state / "cursor.json")
    (state / "cursor.json").write_text(json.dumps({"schema_version": 1, "last_event_id": 9}))
    with pytest.raises(relay.ObservationError, match="ahead of ledger"):
        relay.read_position(db, relay.read_cursor(state / "cursor.json"))


@pytest.mark.parametrize(
    "origin",
    [
        "http://langfuse.example",
        "https://user@langfuse.example",
        "https://langfuse.example:444",
        "https://langfuse.example/api",
        "https://langfuse.example?query",
        "https://langfuse.example#fragment",
        "https://other.example",
    ],
)
def test_origin_must_exactly_match_tunnel_destination(origin):
    with pytest.raises(relay.ObservationError):
        relay._validated_origin(origin, "langfuse.example:443")
    assert relay._validated_origin(
        "https://LANGFUSE.example/", "langfuse.example:443"
    ) == "https://langfuse.example"


def test_client_requires_uds_and_closes_http_even_if_shutdown_fails(monkeypatch):
    captured = {}

    class Transport:
        def __init__(self, **kwargs): captured["transport"] = kwargs

    class HttpClient:
        def __init__(self, **kwargs): captured["http"] = kwargs
        def close(self): captured["closed"] = True

    class Langfuse:
        def __init__(self, **kwargs): captured["langfuse"] = kwargs
        def shutdown(self): raise RuntimeError("shutdown failed")

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(HTTPTransport=Transport, Client=HttpClient))
    import langfuse
    monkeypatch.setattr(langfuse, "Langfuse", Langfuse)
    env = {
        "LANGFUSE_PUBLIC_KEY": "pk",
        "LANGFUSE_SECRET_KEY": "sk",
        "LANGFUSE_HOST": "https://langfuse.example",
        "CAMPAIGN_OBSERVATION_EGRESS_DESTINATION": "langfuse.example:443",
        "CAMPAIGN_OBSERVATION_EGRESS_SOCKET": "/run/private/egress.sock",
    }
    for key, value in env.items(): monkeypatch.setenv(key, value)
    handle = relay.make_client()
    assert captured["transport"] == {"uds": "/run/private/egress.sock"}
    with pytest.raises(RuntimeError, match="shutdown failed"):
        handle.close()
    assert captured["closed"] is True


def test_cursor_health_and_lock_are_private_files(tmp_path):
    db, state = tmp_path / "judgements.db", tmp_path / "observer"
    _ledger(db, count=1)
    relay.Tailer(db_path=db, state_dir=state, client_factory=lambda: _Client()).step()
    assert not (state / "cursor.json").exists()
    for name in (relay.STATE_DB_NAME, "health.json", "cursor.lock"):
        assert (state / name).stat().st_mode & 0o777 == 0o600
    assert json.loads((state / "health.json").read_text())["dead_letter_count"] == 0
