"""bin/swiss.py per docs/design/priority-tournament.md: football points, random first round, later rounds paired on similar standing, never a repeated pair, rounds to ceil(log2 N), standings valid after every round."""
import math

import pytest

from bin import swiss

def _items(*ids):
    return [swiss.Item(id=i, content=f"content of {i}") for i in ids]

def _pool(*ids, seed=7, rubric_version=1):
    return swiss.new_pool(_items(*ids), rubric_id="pair-wheel-v2",
                          rubric_version=rubric_version, seed=seed)

def _numbered_pool(n, seed=7):
    ids = [f"i{n:02d}" for n in range(n)]
    return _pool(*ids, seed=seed), ids

def test_win_is_three_draw_is_one_loss_is_zero():
    pool = _pool("a", "b", "c", "d")
    swiss.record(pool, round=1, item_a="a", item_b="b",
                 verdict="a-wins-big")
    swiss.record(pool, round=1, item_a="c", item_b="d",
                 verdict="tie")
    points = {s.item_id: s.points for s in swiss.standings(pool)}
    assert points == {"a": swiss.WIN_POINTS, "b": swiss.LOSS_POINTS,
                      "c": swiss.DRAW_POINTS, "d": swiss.DRAW_POINTS}
    assert (swiss.WIN_POINTS, swiss.DRAW_POINTS, swiss.LOSS_POINTS) == (3, 1, 0)

def test_both_win_verdict_strengths_score_the_same_three_points():
    pool = _pool("a", "b", "c", "d")
    swiss.record(pool, round=1, item_a="a", item_b="b",
                 verdict="a-wins")
    swiss.record(pool, round=1, item_a="c", item_b="d",
                 verdict="b-wins-big")
    points = {s.item_id: s.points for s in swiss.standings(pool)}
    assert points == {"a": 3, "b": 0, "c": 0, "d": 3}, (
        "margin is preference strength, not a different number of points"
    )

def test_standings_rank_by_points_descending():
    pool = _pool("a", "b", "c")
    swiss.record(pool, round=1, item_a="a", item_b="b",
                 verdict="a-wins-big")
    swiss.record(pool, round=2, item_a="a", item_b="c",
                 verdict="tie")
    table = swiss.standings(pool)
    assert [s.item_id for s in table] == ["a", "c", "b"]
    assert [s.rank for s in table] == [1, 2, 3]
    assert table[0].points == 4 and table[0].wins == 1 and table[0].draws == 1

def test_round_one_is_reproducible_and_seed_dependent():
    def draw(seed):
        pool, _ids = _numbered_pool(8, seed=seed)
        return [(m.item_a, m.item_b) for m in swiss.pair_round(pool, 1).matches]

    assert draw(11) == draw(11)
    assert draw(11) != draw(12)

def test_odd_pool_yields_exactly_one_bye_per_round():
    pool, ids = _numbered_pool(9)
    for number in range(1, swiss.rounds_total(pool) + 1):
        played = swiss.pair_round(pool, number)
        assert len(played.byes) == 1
        assert len(played.matches) == 4
        assert len(set(played.byes) | {m.item_a for m in played.matches}
                   | {m.item_b for m in played.matches}) == 9
        for match in played.matches:
            swiss.record_match(pool, match, "a-wins-big")

def _registered_pair_rubrics():
    """Enumerated from WHEEL_SEED_TEMPLATES so a rubric added to judgement.py is covered without anybody remembering to add it."""
    from bin import judgement

    return {
        name: definition
        for name, _v, definition, _p, _i in judgement.WHEEL_SEED_TEMPLATES
        if definition.get("judgement_kind") == "pair"
    }

def test_the_default_rubric_can_actually_separate_a_pool():
    """Judging a pool entirely under DEFAULT_TEMPLATE_NAME must produce distinct points, not a flat zero table ranked by item id."""
    from bin import judgement

    definition = _registered_pair_rubrics()[judgement.DEFAULT_TEMPLATE_NAME]
    a_wins = next(
        v for v in definition["verdict_enum"]
        if v.startswith("a-") and v not in swiss.DISCARD_VERDICTS
    )

    pool, ids = _numbered_pool(4)
    played = swiss.pair_round(pool, 1)
    for match in played.matches:
        swiss.record_match(pool, match, a_wins)

    table = swiss.standings(pool)
    assert {s.points for s in table} != {0}, (
        "every comparison under the default rubric scored nothing"
    )
    assert max(s.points for s in table) == swiss.WIN_POINTS

def test_a_bye_is_not_repeated_while_an_item_has_none():
    pool, _ids = _numbered_pool(5)
    seen = []
    for number in range(1, 4):
        played = swiss.pair_round(pool, number)
        seen.extend(played.byes)
        for match in played.matches:
            swiss.record_match(pool, match, "tie")
    assert len(seen) == len(set(seen)), "five items, three rounds, no repeat bye"

def test_a_bye_is_not_a_result_and_is_paired_first_next_round():
    """A bye scoring 0 and counted as played would be identical to a loss, and pairing_order would seat the unjudged item among the losers."""
    pool, _ids = _numbered_pool(3)
    played = swiss.pair_round(pool, 1)
    (bye_id,) = played.byes
    for match in played.matches:
        swiss.record_match(pool, match, "a-wins-big")

    table = {s.item_id: s for s in swiss.standings(pool)}
    assert table[bye_id].points == 0
    assert table[bye_id].played == 0 and table[bye_id].byes == 1

    loser = next(s.item_id for s in table.values()
                 if s.losses == 1 and s.item_id != bye_id)
    assert table[loser].points == 0 and table[loser].played == 1
    assert swiss.pairing_order(pool)[0] == bye_id

def test_round_count_is_ceil_log2_of_the_pool():
    for n in (2, 3, 8, 9, 32, 33, 64):
        pool, _ids = _numbered_pool(n)
        assert swiss.rounds_total(pool) == math.ceil(math.log2(n))
    assert swiss.rounds_total(_pool("solo")) == 0

def _verdict_for(a, b):
    """Deterministic stand-in judge: higher index matters more, with a scattering of genuine draws."""
    if (int(a[1:]) + int(b[1:])) % 7 == 0:
        return "tie"
    return "a-wins-big" if int(a[1:]) > int(b[1:]) else "b-wins-big"

def test_full_thirty_three_item_run_never_repeats_a_pair():
    pool, ids = _numbered_pool(33)
    assert swiss.rounds_total(pool) == 6

    all_keys = []
    for number in range(1, swiss.rounds_total(pool) + 1):
        played = swiss.pair_round(pool, number)
        assert len(played.byes) == 1, f"round {number} must have exactly one bye"
        assert len(played.matches) == 16
        for match in played.matches:
            all_keys.append(match.pair_key)
            swiss.record_match(pool, match,
                               _verdict_for(match.item_a, match.item_b))

        table = swiss.standings(pool)
        assert [s.item_id for s in table] and len(table) == 33, (
            f"standings must be well defined after round {number}"
        )
        wins = sum(1 for r in pool.results if r.outcome in ("a", "b"))
        draws = sum(1 for r in pool.results if r.outcome == "draw")
        assert sum(s.points for s in table) == 3 * wins + 2 * draws
        assert sum(s.played for s in table) == 2 * len(pool.results)

    assert len(all_keys) == len(set(all_keys)) == 96
    assert swiss.repeated_pairs(pool) == []

def test_pair_key_is_orientation_independent_and_rubric_scoped():
    forward = swiss.pair_key("A", "B", "pair-wheel-v2", 1)
    backward = swiss.pair_key("B", "A", "pair-wheel-v2", 1)
    assert forward == backward
    assert forward != swiss.pair_key("A", "B", "pair-wheel-v2", 2)
    assert forward != swiss.pair_key("A", "B", "single-idea-v1", 1)

def test_an_item_entering_late_starts_at_zero_and_reasks_nothing():
    pool = _pool("a", "b", "c", "d")
    first = swiss.pair_round(pool, 1)
    for match in first.matches:
        swiss.record_match(pool, match, "a-wins-big")
    keys_before = {r.pair_key for r in pool.results}

    swiss.add_item(pool, swiss.Item(id="late", content="content of late"))
    assert swiss.standing_for(pool, "late").points == 0
    assert swiss.pairing_order(pool)[0] == "late"

    second = swiss.pair_round(pool, 2)
    assert keys_before.isdisjoint({m.pair_key for m in second.matches})

def test_unknown_verdict_is_refused_unless_a_default_is_given():
    pool = _pool("a", "b")
    assert "a-verdict-no-rubric-emits" not in swiss.VERDICT_OUTCOMES
    with pytest.raises(ValueError, match="not scored by any registered rubric"):
        swiss.record(pool, round=1, item_a="a", item_b="b",
                     verdict="a-verdict-no-rubric-emits")
    swiss.record(pool, round=1, item_a="a", item_b="b",
                 verdict="a-verdict-no-rubric-emits",
                 default_outcome=swiss.OUTCOME_SKIP)
    assert [s.points for s in swiss.standings(pool)] == [0, 0]

def test_a_judged_skip_is_never_asked_again():
    """Both sides leave a skip on played == 0, so pairing_order seats them first and the same pair is re-drawn; without remembering the question a pool of skips re-asks the same pairings forever."""
    pool, _ids = _numbered_pool(4)
    first = swiss.pair_round(pool, 1)
    asked = [frozenset({m.item_a, m.item_b}) for m in first.matches]
    for match in first.matches:
        swiss.record_match(pool, match, "skip")

    assert all(s.played == 0 and s.rank == 0 for s in swiss.standings(pool)), (
        swiss.A_SKIP_MUST_NOT_AWARD_A_RANK_SO_IT_TAKES_THE_SAME_PATH_A_BYE_TAKES
    )
    second = swiss.pair_round(pool, 2)
    redrawn = [frozenset({m.item_a, m.item_b}) for m in second.matches]
    assert not (set(asked) & set(redrawn)), (
        swiss.ASKED_IS_NOT_PLAYED_SO_A_SKIPPED_PAIR_IS_REMEMBERED_WITHOUT_BEING_SCORED
    )

def test_a_foreign_row_replayed_inert_establishes_nothing_at_all():
    """OUTCOME_SKIP for a row from another vocabulary: no result, no played count, no rank, and the pair may be asked again."""
    pool = _pool("a", "b", "c", "d")
    assert swiss.record(pool, round=1, item_a="a", item_b="b",
                        verdict="tie-both-important",
                        default_outcome=swiss.OUTCOME_SKIP) is None
    swiss.record(pool, round=1, item_a="c", item_b="d",
                 verdict="a-wins-big")
    table = {s.item_id: s for s in swiss.standings(pool)}
    assert (table["a"].points, table["a"].played, table["a"].rank) == (0, 0, 0)
    assert (table["b"].points, table["b"].played, table["b"].rank) == (0, 0, 0)
    assert frozenset({"a", "b"}) in {
        frozenset(pair) for pair in swiss.unplayed_pairs(pool)
    }, (
        swiss.A_SKIP_MUST_NOT_AWARD_A_RANK_SO_IT_TAKES_THE_SAME_PATH_A_BYE_TAKES
    )

def _points_from_history(pool):
    """Independent points table: re-derive from history, not from _stats."""
    totals = {item_id: 0 for item_id in swiss.active_ids(pool)}
    for entry in swiss.history(pool):
        if entry.stale:
            continue
        if entry.outcome == swiss.OUTCOME_DRAW:
            totals[entry.item_a] += 1
            totals[entry.item_b] += 1
        elif entry.outcome == swiss.OUTCOME_A:
            totals[entry.item_a] += 3
        elif entry.outcome == swiss.OUTCOME_B:
            totals[entry.item_b] += 3
    return totals

def _play(pool, number):
    drawn = swiss.pair_round(pool, number)
    for match in drawn.matches:
        swiss.record_match(pool, match, _verdict_for(match.item_a, match.item_b))
    return drawn

def test_rounds_cap_defaults_to_the_full_ordering():
    for n, expected in ((2, 1), (3, 2), (9, 4), (33, 6)):
        pool, _ids = _numbered_pool(n)
        assert swiss.rounds_cap(pool) == expected == swiss.rounds_total(pool)

def test_a_campaign_may_cap_the_rounds_short_of_a_full_ordering():
    pool, _ids = _numbered_pool(33)
    assert swiss.rounds_cap(pool, 3) == 3
    assert swiss.rounds_remaining(pool, 0, override=3) == 3
    assert swiss.rounds_remaining(pool, 2, override=3) == 1
    assert swiss.rounds_remaining(pool, 3, override=3) == 0
    assert swiss.rounds_remaining(pool, 9, override=3) == 0, (
        "past the cap the remainder floors at zero, it does not go negative"
    )
    assert swiss.is_settled(pool, 3, override=3) is True
    assert swiss.is_settled(pool, 2, override=3) is False
    assert swiss.is_settled(pool, 5) is False, (
        "without an override the default cap of six still governs"
    )
    assert swiss.is_settled(pool, 6) is True

def test_max_rounds_is_the_last_round_that_can_seat_a_new_pair():
    for n in (2, 3, 5, 9, 33):
        pool, _ids = _numbered_pool(n)
        assert swiss.max_rounds(pool) == n - 1
    assert swiss.max_rounds(_pool("solo")) == 0

    pool = _pool("a", "b", "c", "d", "e")
    assert swiss.max_rounds(pool) == 4 and swiss.rounds_total(pool) == 3
    swiss.discard(pool, "e", "discard-a", round=1)
    assert swiss.max_rounds(pool) == 3, "a discard shrinks what can still be played"
    assert swiss.rounds_total(pool) == 3, (
        "while the schedule counts entrants and does not shrink"
    )

def test_pairable_pairs_run_out_only_when_every_pair_has_met():
    pool = _pool("a", "b", "c")
    assert swiss.has_pairable_pair(pool)
    assert sorted(swiss.unplayed_pairs(pool)) == [("a", "b"), ("a", "c"), ("b", "c")]

    swiss.record(pool, round=1, item_a="a", item_b="b", verdict="a-wins-big")
    swiss.record(pool, round=2, item_a="a", item_b="c", verdict="tie")
    assert swiss.unplayed_pairs(pool) == [("b", "c")]
    assert swiss.has_pairable_pair(pool)

    swiss.record(pool, round=3, item_a="b", item_b="c", verdict="b-wins-big")
    assert swiss.unplayed_pairs(pool) == []
    assert not swiss.has_pairable_pair(pool), (
        "three items have three comparisons in them and no more"
    )
    assert swiss.max_rounds(pool) == 2 and len(swiss.history(pool)) == 3

def test_a_rubric_revision_reopens_the_comparison_space():
    pool = _pool("a", "b", "c")
    for number, (x, y) in enumerate([("a", "b"), ("a", "c"), ("b", "c")], 1):
        swiss.record(pool, round=number, item_a=x, item_b=y,
                     verdict="a-wins-big")
    assert not swiss.has_pairable_pair(pool)

    swiss.revise_rubric(pool, rubric_version=2)
    assert len(swiss.unplayed_pairs(pool)) == 3, (
        "stale matches neither score nor block a rematch, so the new rubric "
        "version has every pair to ask again"
    )
    assert swiss.has_pairable_pair(pool)

def test_a_discard_can_empty_the_comparison_space():
    pool = _pool("a", "b", "c")
    swiss.discard(pool, "b", "discard-b", round=1)
    swiss.discard(pool, "c", "discard-a", round=1)
    assert swiss.active_ids(pool) == ["a"]
    assert swiss.unplayed_pairs(pool) == [] and not swiss.has_pairable_pair(pool)
    assert swiss.max_rounds(pool) == 0
