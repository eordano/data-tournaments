"""The exporter cursor lock is process-wide, not merely thread-safe."""

import multiprocessing
import queue
import sqlite3

import pytest

from bin import campaign_observation_relay as relay
from tests.test_campaign_observation_relay import _ledger


def test_independent_processes_cannot_regress_shared_cursor(tmp_path, monkeypatch):
    db = tmp_path / "judgements.db"
    state = tmp_path / "observer"
    _ledger(db, count=2)
    context = multiprocessing.get_context("fork")
    first_started = context.Event()
    release_first = context.Event()
    delivered = context.Queue()

    def slow_delivery(event, _client):
        delivered.put(event["id"])
        if event["id"] == 1:
            first_started.set()
            assert release_first.wait(5)
        return relay.stable_event_id(event)

    def run_one_step():
        relay.Tailer(db_path=db, state_dir=state, client_factory=object).step()

    monkeypatch.setattr(relay, "deliver_event", slow_delivery)
    one = context.Process(target=run_one_step)
    two = context.Process(target=run_one_step)
    one.start()
    assert first_started.wait(5)
    two.start()
    assert delivered.get(timeout=2) == 1
    with pytest.raises(queue.Empty):
        delivered.get(timeout=0.2)
    release_first.set()
    one.join(5)
    two.join(5)
    assert (one.exitcode, two.exitcode) == (0, 0)
    assert delivered.get(timeout=2) == 2
    assert relay.read_cursor(state / "cursor.json") == 2
    assert relay.read_state(state).dead_letter_count == 0


def test_independent_processes_serialize_poison_quarantine_and_next_delivery(
    tmp_path, monkeypatch
):
    db = tmp_path / "judgements.db"
    state = tmp_path / "observer"
    _ledger(db, count=2)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE campaign_automation_event SET detail_json='{' WHERE id=1"
        )
    context = multiprocessing.get_context("fork")
    delivered = context.Queue()

    def delivery(event, _client):
        delivered.put(event["id"])
        return relay.stable_event_id(event)

    def run_one_step():
        relay.Tailer(db_path=db, state_dir=state, client_factory=object).step()

    monkeypatch.setattr(relay, "deliver_event", delivery)
    workers = [context.Process(target=run_one_step) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(5)
        assert worker.exitcode == 0
    assert delivered.get(timeout=2) == 2
    with pytest.raises(queue.Empty):
        delivered.get(timeout=0.2)
    assert relay.read_state(state) == relay.StateSnapshot(
        cursor=2, dead_letter_count=1
    )
