"""Discard is a per-side pool exit, not a loss (docs/design/priority-tournament.md): `discard-a`/`discard-b` eject the named item immediately (never paired again, absent from standings, outstanding queue rows withdrawn); the item beside it gets no result, no points, no played count and a seat at the front of the next draw, exactly like a bye."""
import sqlite3

import pytest

from bin import swiss

def _conn(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn

def _wheel_domain(name="discard-domain", count=9):
    from bin import domains, prompts
    prompts.push(f"card-generator:{name}", "Generate work orders.",
                 labels=["production"])
    prompts.push(f"judge-instructions:{name}", "Judge work orders.",
                 labels=["production"])
    domain_id = domains.create_domain(
        name=name,
        description="work orders for the priority tournament",
        corpus_source={"kind": "inline", "items": [{"text": "x"}]},
        rubric="pair-wheel-v2",
    )
    payloads = [
        {"kind": "work-order", "title": f"order {i}", "body": f"body {i}",
         "source_ref": f"ref-{i}"}
        for i in range(count)
    ]
    return domain_id, payloads

def _pool(*ids, seed=5):
    return swiss.new_pool(
        [swiss.Item(id=i, content=f"content of {i}") for i in ids],
        rubric_id="pair-wheel-v2", rubric_version=1, seed=seed,
    )

def test_discard_a_ejects_a_and_leaves_b_in_the_pool():
    pool = _pool("bad", "good", "c", "d")
    assert swiss.record(pool, round=1, item_a="bad", item_b="good",
                        verdict="discard-a") is None
    assert swiss.active_ids(pool) == ["good", "c", "d"]
    assert [d.item_id for d in swiss.discards(pool)] == ["bad"]
    assert {s.item_id for s in swiss.standings(pool)} == {"good", "c", "d"}

def test_discard_b_ejects_b_and_leaves_a_in_the_pool():
    pool = _pool("good", "bad", "c", "d")
    assert swiss.record(pool, round=1, item_a="good", item_b="bad",
                        verdict="discard-b") is None
    assert swiss.active_ids(pool) == ["good", "c", "d"]
    assert [d.item_id for d in swiss.discards(pool)] == ["bad"]

def test_a_malformed_a_never_takes_a_good_b_down_with_it():
    """A discard used to remove BOTH sides; the good card must survive and stay pairable."""
    pool = _pool("malformed", "good", "c", "d")
    swiss.record(pool, round=1, item_a="malformed", item_b="good",
                 verdict="discard-a")

    assert "good" in swiss.active_ids(pool)
    assert swiss.standing_for(pool, "good") is not None
    still_askable = {frozenset(pair) for pair in swiss.unplayed_pairs(pool)}
    assert frozenset({"good", "c"}) in still_askable
    assert frozenset({"good", "d"}) in still_askable
    assert all("malformed" not in pair for pair in still_askable)

def test_the_survivor_of_a_discarded_pairing_gets_no_result():
    pool = _pool("bad", "survivor", "c", "d")
    swiss.record(pool, round=1, item_a="bad", item_b="survivor",
                 verdict="discard-a")

    assert pool.results == [], "a discard is not a match result"
    survivor = swiss.standing_for(pool, "survivor")
    assert survivor.played == 0, (
        swiss.A_DISCARDED_PAIRING_PRODUCES_NO_RESULT_SO_THE_SURVIVOR_IS_SEATED_LIKE_A_BYE
    )
    assert (survivor.points, survivor.wins, survivor.draws,
            survivor.losses, survivor.byes) == (0, 0, 0, 0, 0)

def test_the_survivor_is_seated_before_items_that_have_played_like_a_bye():
    """Nothing was established about the survivor, so it is drawn first, the seat pairing_order gives a byed item."""
    pool = _pool("w", "l", "bad", "survivor")
    swiss.record(pool, round=1, item_a="w", item_b="l", verdict="a-wins-big")
    swiss.record(pool, round=1, item_a="bad", item_b="survivor",
                 verdict="discard-a")

    order = swiss.pairing_order(pool)
    assert order[0] == "survivor", (
        f"expected the survivor drawn first, got {order}"
    )
    played = {s.item_id: s.played for s in swiss.standings(pool)}
    assert played == {"survivor": 0, "w": 1, "l": 1}

    byed = _pool("x", "y", "z")
    first = swiss.pair_round(byed, 1)
    (bye_id,) = first.byes
    for match in first.matches:
        swiss.record_match(byed, match, "a-wins-big")
    assert swiss.pairing_order(byed)[0] == bye_id
    assert swiss.standing_for(byed, bye_id).played == 0

def test_discard_removes_the_item_from_every_later_round():
    pool = _pool(*[f"i{n}" for n in range(9)])
    first = swiss.pair_round(pool, 1)
    for match in first.matches:
        swiss.record_match(pool, match, "a-wins-big")

    gone = first.matches[0].item_b
    swiss.discard(pool, gone, "discard-b", round=1)

    assert gone not in swiss.active_ids(pool)
    for number in range(2, swiss.rounds_total(pool) + 1):
        drawn = swiss.pair_round(pool, number)
        appearing = {m.item_a for m in drawn.matches} | {m.item_b for m in drawn.matches}
        assert gone not in appearing | set(drawn.byes), (
            f"round {number} paired an item the judge threw out"
        )
        for match in drawn.matches:
            swiss.record_match(pool, match, "a-wins-big")

def test_a_discarded_item_is_absent_from_standings_not_zero():
    pool = _pool("winner", "loser", "thrown-out")
    swiss.record(pool, round=1, item_a="winner", item_b="loser",
                 verdict="a-wins-big")
    swiss.record(pool, round=2, item_a="thrown-out", item_b="loser",
                 verdict="a-wins-big")
    swiss.discard(pool, "thrown-out", "discard-a", round=2)

    table = {s.item_id: s for s in swiss.standings(pool)}
    assert "thrown-out" not in table, "a discard is not a score of zero"
    assert table["loser"].points == 0 and table["loser"].played == 2, (
        "zero is a real position, occupied by items that lost honestly"
    )
    assert swiss.standing_for(pool, "thrown-out") is None

def test_discard_refuses_a_verdict_that_does_not_discard():
    pool = _pool("a", "b")
    for verdict in ("a-wins-big", "tie", "neither-good", "incoherent"):
        with pytest.raises(ValueError, match="does not discard"):
            swiss.discard(pool, "a", verdict)
    assert swiss.discards(pool) == []
