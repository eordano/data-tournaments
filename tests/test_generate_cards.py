import contextlib
import json
import pathlib
import sqlite3

import dspy
import pytest

from bin import generate_cards as gc
from bin import swiss
from bin.generators import card_gen
from bin.generators.card_gen import Card
from bin.workorder import WorkOrderDraft
from tests.conftest import (
    U1,
    _scripted_lm,
    connect,
    enqueue_round,
    execute,
    hermetic_git_env,
    make_domain,
    one,
    pending_rows,
    query,
    resolve_pending,
    wheel_domain,
)

@pytest.fixture
def fresh_fabric_with_domain(judgement_fabric, tmp_data_home):
    return tmp_data_home / "judgements.db"

def _make_inline_domain(name="test-domain", items=None):
    items = items or [{"text": "Item one"}, {"text": "Item two"}]
    return make_domain(name, {"kind": "inline", "items": items}, "Test domain")

def _corpus(name):
    from bin import domains
    return list(gc._iter_corpus(domains.get_domain(name)))

def _cards_lm(*cards):
    """One scripted completion per (title, body)."""
    return _scripted_lm(*({"cards": [{"title": t, "body": b}]} for t, b in cards))

def _capture_enqueue(monkeypatch):
    """Replace gc._enqueue_pairs with a sink; returns the list it fills."""
    captured = []
    monkeypatch.setattr(gc, "_enqueue_pairs",
                        lambda _d, items, _r, rounds=None: captured.extend(items) or 0)
    return captured

def _payloads_of(rows):
    return [json.loads(r["trace_payload"]) for r in rows]

def _pending_payloads(fabric):
    return _payloads_of(pending_rows(fabric))

def _bound_rows(fabric):
    """Every queue row joined to its config's rater type and template name, by match_id."""
    return query(
        fabric,
        "SELECT p.match_id, p.trace_payload, p.domain_id, c.rater_type, "
        "       t.name AS template_name "
        "FROM pending_judgement p "
        "JOIN job_configuration c ON c.id = p.config_id "
        "JOIN eval_template t ON t.id = c.template_id "
        "ORDER BY p.match_id"
    )

def _match_ids(fabric, where="", params=()):
    return [r[0] for r in query(
        fabric, f"SELECT match_id FROM pending_judgement {where} ORDER BY match_id", params)]

def test_run_generates_cards_and_enqueues_pairs(fresh_fabric_with_domain):
    _make_inline_domain(items=[
        {"text": "first item"}, {"text": "second item"}, {"text": "third item"}
    ])
    dspy.settings.configure(lm=_cards_lm(
        ("Card from item 1", "body 1"), ("Card from item 2", "body 2"),
        ("Card from item 3", "body 3"),
    ))
    result = gc.run("test-domain", seed=42)
    assert result.cards_generated == 3
    assert result.pairs_enqueued == 1

    payloads = _pending_payloads(fresh_fabric_with_domain)
    assert len(payloads) >= 1
    assert "card_a" in payloads[0] and "card_b" in payloads[0]

def test_repeated_runs_use_unique_match_ids(fresh_fabric_with_domain):
    _make_inline_domain(items=[{"text": "first"}, {"text": "second"}])
    dspy.settings.configure(lm=_cards_lm(
        ("First A", "body"), ("First B", "body"), ("Second A", "body"), ("Second B", "body"),
    ))
    assert gc.run("test-domain", seed=1).pairs_enqueued == 1
    assert gc.run("test-domain", seed=2).pairs_enqueued == 1

    assert _match_ids(fresh_fabric_with_domain) == [0, 1]

def _ab_domain():
    _make_inline_domain(items=[{"text": "first"}, {"text": "second"}])
    dspy.settings.configure(lm=_cards_lm(("A", "body"), ("B", "body")))

def test_second_domain_does_not_multiply_pending_rows(fresh_fabric_with_domain):
    _make_inline_domain(name="domain-one", items=[{"text": "a"}, {"text": "b"}])
    _make_inline_domain(name="domain-two", items=[{"text": "c"}, {"text": "d"}])
    dspy.settings.configure(lm=_cards_lm(
        ("A1", "body"), ("B1", "body"), ("A2", "body"), ("B2", "body"),
    ))
    assert gc.run("domain-one", seed=1).pairs_enqueued == 1
    assert gc.run("domain-two", seed=2).pairs_enqueued == 1

    counts = query(fresh_fabric_with_domain,
                   "SELECT domain_id, COUNT(*) FROM pending_judgement GROUP BY domain_id")
    assert sorted(n for _, n in counts) == [1, 1]

@contextlib.contextmanager
def _card_gen_scripted(exceptions_by_call, good_title="ok"):
    """Swap gc.CardGen for one whose forward raises ``exceptions_by_call[n]`` on the n-th (1-based) call and otherwise yields one card; yields the call counter."""
    calls = {"n": 0}

    class ScriptedCardGen(card_gen.CardGen):
        def forward(self, *, corpus_text):
            calls["n"] += 1
            exc = exceptions_by_call.get(calls["n"])
            if exc is not None:
                raise exc
            return type(
                "P", (), {"cards": [Card(title=f"{good_title}{calls['n']}", body="b")]}
            )()

    gc.CardGen = ScriptedCardGen
    try:
        yield calls
    finally:
        gc.CardGen = card_gen.CardGen

def _run_with_failing_gen(exceptions_by_call, good_title="ok"):
    with _card_gen_scripted(exceptions_by_call, good_title):
        return gc.run("test-domain", seed=1)

def test_run_continues_on_per_item_error(fresh_fabric_with_domain):
    _make_inline_domain(items=[{"text": "good"}, {"text": "bad"}, {"text": "good2"}])
    result = _run_with_failing_gen({2: RuntimeError("LM exploded")}, good_title="t")
    assert result.cards_generated == 2
    assert result.errors == 1
    assert result.failures == {"error": 1}

def test_run_truncation_yields_no_card_for_that_item(fresh_fabric_with_domain):
    _make_inline_domain(items=[{"text": "a"}, {"text": "b"}])
    result = _run_with_failing_gen({1: card_gen.CardGenTruncation("cut off")})

    assert result.cards_generated == 1
    assert result.failures == {"truncation": 1}

def _generation_lm_kwargs(monkeypatch, **env):
    from bin import optimize

    captured = {}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        optimize.dspy, "LM", lambda **kwargs: captured.update(kwargs) or object(),
    )
    gc._build_generation_lm()
    return captured

def test_run_systemic_breaker_resets_on_success(fresh_fabric_with_domain):
    _make_inline_domain(items=[{"text": t} for t in "abcdef"])

    conn_err = RuntimeError("Cannot connect to host 127.0.0.1:5663")
    result = _run_with_failing_gen({1: conn_err, 2: conn_err, 4: conn_err, 5: conn_err})

    assert result.aborted_reason == ""
    assert result.errors == 4
    assert result.cards_generated == 2

def test_run_per_item_failures_do_not_trip_breaker(fresh_fabric_with_domain):
    _make_inline_domain(items=[{"text": t} for t in "abcde"])

    result = _run_with_failing_gen({
        1: card_gen.CardGenTimeout("slow"),
        2: card_gen.CardGenParseError("bad"),
        3: card_gen.CardGenTimeout("slow again"),
        4: card_gen.CardGenParseError("bad again"),
    })

    assert result.aborted_reason == ""
    assert result.errors == 4
    assert result.cards_generated == 1

def test_env_loader_never_overrides_real_environment(tmp_path, monkeypatch):
    from bin.env_loader import load_dotenv

    (tmp_path / ".env").write_text("DEMO_KEY_A=from_dotenv\nDEMO_KEY_B=only_dotenv\n")
    monkeypatch.setenv("DEMO_KEY_A", "from_real_env")
    monkeypatch.delenv("DEMO_KEY_B", raising=False)

    load_dotenv(start=tmp_path)

    import os
    assert os.environ["DEMO_KEY_A"] == "from_real_env"
    assert os.environ["DEMO_KEY_B"] == "only_dotenv"
    monkeypatch.delenv("DEMO_KEY_B", raising=False)

def test_iter_filesystem_skips_hidden_tool_dirs(tmp_path):
    from bin.corpus import iter_filesystem_paths

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('real code')")
    for tool_dir in (".claude/skills/foo", ".cursor", ".vscode", ".idea"):
        d = tmp_path / tool_dir
        d.mkdir(parents=True)
        (d / "config.py").write_text("# agent config, not product code")

    paths = list(iter_filesystem_paths({"root": str(tmp_path), "glob": "**/*.py"}))
    assert [p.name for p in paths] == ["app.py"]

class _DraftingGen:
    """WorkOrderGen stand-in: one fixed draft per call."""
    signature = type("Sig", (), {"instructions": "draft work orders"})()

    def __init__(self, **_kw):
        pass

    def __call__(self, **_kw):
        return type("P", (), {"work_orders": [
            WorkOrderDraft(title="t", goal="g", plan="p")
        ]})()


def test_missing_only_resumes_after_covered_reports_without_using_budget(fresh_fabric_with_domain, monkeypatch):
    _make_inline_domain(items=[{'text':'first', 'source_ref':'issue:1'}, {'text':'second', 'source_ref':'issue:2'}])
    monkeypatch.setattr(gc, 'WorkOrderGen', _DraftingGen)
    dspy.settings.configure(lm=_cards_lm(('unused', 'unused')))
    captured = _capture_enqueue(monkeypatch)
    for _ in range(3):
        gc.run('test-domain', limit=1, artifact='work-order', missing_only=True)
    assert [payload['source_ref'] for payload in captured] == ['issue:1', 'issue:2']

def _git_corpus(tmp_path):
    """Throwaway git repo with one committed corpus file."""
    import subprocess
    root = tmp_path / "gitrepo"
    root.mkdir()
    (root / "mod.py").write_text("def f():\n    return 1\n")
    env = hermetic_git_env(root)
    for args in (["git", "init", "-q"],
                 ["git", "add", "mod.py"],
                 ["git", "-c", "user.name=t", "-c", "user.email=t@t",
                  "commit", "-qm", "seed"]):
        subprocess.run(args, cwd=root, env=env, check=True)
    return root

def _drafted_work_orders(monkeypatch, name, root):
    """Generate work orders for a filesystem domain over ``root`` with the drafting stand-ins; returns the enqueued payloads."""
    from bin.generators import explorer

    def explore(*, root, files, **_kw):
        """Stand-in for the ReAct explorer (needs a live model): one draft against the first corpus file."""
        first = files.splitlines()[0].split(" (")[0]
        ref = str(pathlib.Path(root) / first)
        return [(WorkOrderDraft(title="t", goal="g", plan="p"), ref)], []

    monkeypatch.setattr(gc, "WorkOrderGen", _DraftingGen)
    monkeypatch.setattr(explorer, "explore", explore)
    make_domain(name, {"kind": "filesystem", "root": str(root), "glob": "*.py"})
    captured = _capture_enqueue(monkeypatch)
    gc.run(name, seed=1, artifact="work-order")
    assert captured, "expected work-order payloads"
    return captured

def _make_single_domain(name="single-domain", items=None,
                        rubric="single-execution-v1"):
    items = items or [{"text": "Item one"}, {"text": "Item two"}, {"text": "Item three"}]
    return make_domain(name, {"kind": "inline", "items": items},
                       "Single-judgement domain", rubric)

def test_enqueue_singles_continues_match_ids_across_runs(fresh_fabric_with_domain):
    domain_id = _make_single_domain(name="single-continue")
    assert gc.enqueue_singles(domain_id, [{"title": "A", "body": "b"}]) == 1
    assert gc.enqueue_singles(domain_id, [{"title": "B", "body": "b"}]) == 1

    assert _match_ids(fresh_fabric_with_domain, "WHERE domain_id=?", (domain_id,)) == [0, 1]

def test_run_uses_singles_when_domain_rubric_is_single_kind(
    fresh_fabric_with_domain,
):
    """No flag needed: a single-kind active template selects the singles path, so every artifact gets its own pending row."""
    _make_single_domain(name="auto-single", items=[
        {"text": "first"}, {"text": "second"}, {"text": "third"},
    ], rubric="single-execution-v1")
    dspy.settings.configure(lm=_cards_lm(("C1", "b1"), ("C2", "b2"), ("C3", "b3")))
    result = gc.run("auto-single", seed=3)
    assert result.cards_generated == 3
    assert result.singles_enqueued == 3
    assert result.pairs_enqueued == 0

    payloads = _pending_payloads(fresh_fabric_with_domain)
    assert len(payloads) == 3
    for p in payloads:
        assert "card" in p and "card_a" not in p and "card_b" not in p

def test_run_judgement_kind_flag_forces_singles(fresh_fabric_with_domain):
    _ab_domain()
    result = gc.run("test-domain", seed=5, judgement_kind="single")
    assert result.singles_enqueued == 2
    assert result.pairs_enqueued == 0

    payloads = _pending_payloads(fresh_fabric_with_domain)
    assert all("card" in p and "card_a" not in p for p in payloads)

def test_run_defaults_to_pairs_for_legacy_rubric(fresh_fabric_with_domain):
    _ab_domain()
    result = gc.run("test-domain", seed=5)
    assert result.pairs_enqueued == 1
    assert result.singles_enqueued == 0

def test_single_enqueue_end_to_end_judgement_against_single_rubric(
    fresh_fabric_with_domain,
):
    """generate -> single pending -> write_judgement validates against the single-kind rubric (skip stays valid)."""
    _make_single_domain(name="e2e-single", items=[
        {"text": "one"}, {"text": "two"},
    ], rubric="single-execution-v1")
    dspy.settings.configure(lm=_cards_lm(("C1", "b1"), ("C2", "b2")))
    import judgement

    result = gc.run("e2e-single", seed=9)
    assert result.singles_enqueued == 2

    pending = judgement.list_pending(rater_type="human", limit=10)
    assert len(pending) == 2
    outdef = pending[0]["output_definition"]
    assert outdef["judgement_kind"] == "single"
    assert outdef["wheel"]["n"] == "approve"

    rating_id = judgement.write_judgement(
        pending_id=pending[0]["id"], verdict="approve-with-notes",
        confidence="high", rationale="solid but note the edge case",
        rater=U1,
    )
    assert rating_id
    assert judgement.write_judgement(
        pending_id=pending[1]["id"], verdict="skip", confidence="low",
        rationale=None, rater=U1,
    )
    scores = query(fresh_fabric_with_domain,
                   "SELECT name, value FROM score WHERE rating_id=?", (rating_id,))
    statuses = [r["status"] for r in pending_rows(fresh_fabric_with_domain)]
    assert sorted(s[0] for s in scores) == [
        "judgement.confidence", "judgement.verdict"
    ]
    assert dict(scores)["judgement.verdict"] == "approve-with-notes"
    assert statuses == ["done", "done"]

def test_run_explicit_rubric_overrides_domain_for_kind_and_binding(
    fresh_fabric_with_domain,
):
    """--rubric single-idea-v1 on a legacy pair domain: singles path, rows bound to the explicit rubric's human config."""
    _make_inline_domain(items=[{"text": "first"}])
    dspy.settings.configure(lm=_cards_lm(("A", "body")))
    result = gc.run("test-domain", seed=1, rubric="single-idea-v1")
    assert result.singles_enqueued == 1

    assert _bound_rows(fresh_fabric_with_domain)[0]["template_name"] == "single-idea-v1"

def _wheel_domain(name="round-domain", count=9):
    """A work-order domain bound to pair-wheel-v2, plus `count` payloads."""
    payloads = [
        {"kind": "work-order", "title": f"order {i}", "body": f"body {i}",
         "source_ref": f"ref-{i}"}
        for i in range(count)
    ]
    return wheel_domain(name), payloads

def _enqueued_wheel(name="round-domain", count=9, **kw):
    """A wheel domain with round one already on the queue; returns its id."""
    domain_id, payloads = _wheel_domain(name=name, count=count)
    enqueue_round(domain_id, payloads, **kw)
    return domain_id

def test_advancing_the_round_draws_round_two_from_standings(
    fresh_fabric_with_domain,
):
    domain_id = _enqueued_wheel(count=9)
    first = pending_rows(fresh_fabric_with_domain)
    resolve_pending(first)

    drawn = gc.advance_round(domain_id)
    assert drawn["round_drawn"] == 2
    assert drawn["pairs_enqueued"] == 4
    assert len(drawn["byes"]) == 1
    assert drawn["rounds_cap"] == 4, "nine items play ceil(log2 9) rounds"

    payloads = _pending_payloads(fresh_fabric_with_domain)
    second = [p for p in payloads if p["round"] == 2]
    assert [p["label"] for p in second] == ["R2-5", "R2-6", "R2-7", "R2-8"]
    keys = [p["pair_key"] for p in payloads]
    assert len(keys) == len(set(keys)) == 8, "no pair is asked twice"

    first_bye = {b["item_id"] for p in _payloads_of(first) for b in p["byes"]}
    assert first_bye.isdisjoint(set(drawn["byes"])), (
        "the bye moves on while an item has not had one"
    )

    table = swiss.standings(_pool_of(fresh_fabric_with_domain, domain_id))
    assert len(table) == 9
    assert [s.points for s in table] == [3, 3, 3, 3, 0, 0, 0, 0, 0]
    winners = {p["item_a"] for p in _payloads_of(first)}
    assert {s.item_id for s in table[:4]} == winners, (
        "round two is drawn from the points table, not from a fresh shuffle"
    )
    crossing = [
        p for p in second
        if (p["item_a"] in winners) != (p["item_b"] in winners)
    ]
    assert len(crossing) <= 2, (
        "pairing is standing-driven, so a cross-group pair happens only where "
        "parity forces a float: the round-one bye has played nothing and is "
        "seated ahead of the leaders, which pulls one winner up and leaves an "
        "odd winner group that must float one down. More than two means the "
        f"draw is not following the points table; got {len(crossing)}"
    )
    assert first_bye & set().union(
        *[{p["item_a"], p["item_b"]} for p in crossing]
    ), "the round-one bye is one of the forced crossings"

def test_advancing_an_unfinished_round_refuses_loudly(fresh_fabric_with_domain):
    domain_id = _enqueued_wheel(count=9)
    rows = pending_rows(fresh_fabric_with_domain)
    resolve_pending(rows[:3])

    with pytest.raises(RuntimeError, match="1 judgement"):
        gc.advance_round(domain_id)

    assert len(pending_rows(fresh_fabric_with_domain)) == 4, (
        "a refused advance enqueues nothing"
    )

def _jam_draws(monkeypatch):
    """Make every draw seat no match: the whole pool sits out as byes."""
    monkeypatch.setattr(
        swiss, "pair_round",
        lambda pool, number: swiss.Round(number=number, matches=[],
                                         byes=swiss.active_ids(pool)),
    )

def _drain(fabric, verdict="a-wins"):
    """Judge every pending row, so the next advance is not refused."""
    rows = pending_rows(fabric, status="pending")
    assert rows, "nothing was pending: the round under test enqueued nothing"
    resolve_pending(rows, verdict=verdict)
    return len(rows)

def _pool_of(fabric, domain_id):
    conn = connect(fabric)
    try:
        cfg = gc._human_config_for_rubric(conn, domain_id)
        return gc._load_pool(conn, domain_id, cfg)
    finally:
        conn.close()

def test_advancing_past_the_last_round_reports_a_settled_pool(
    fresh_fabric_with_domain,
):
    """Past ceil(log2 N) every pairing is a rematch: the pre-fix draw stranded the pool as byes and looked identical to a jam."""
    domain_id = _enqueued_wheel(count=4)
    assert _drain(fresh_fabric_with_domain) == 2

    second = gc.advance_round(domain_id)
    assert second["status"] == gc.ROUND_DRAWN
    assert second["round_drawn"] == 2 and second["pairs_enqueued"] == 2
    assert second["last_round"] is True, "four items play ceil(log2 4) = 2 rounds"
    assert second["settled"] is False, "a drawn round is not a settled pool"
    assert _drain(fresh_fabric_with_domain) == 2

    before = len(pending_rows(fresh_fabric_with_domain))
    done = gc.advance_round(domain_id)
    assert done["status"] == gc.ROUND_COMPLETE
    assert done["status"] in gc.TERMINAL_ROUND_STATUSES
    assert done["settled"] is True
    assert done["pairs_enqueued"] == 0 and done["byes"] == []
    assert done["rounds_played"] == 2 and done["rounds_cap"] == 2
    assert "finished" in done["reason"] and "full ordering" in done["reason"]

    rows = pending_rows(fresh_fabric_with_domain)
    assert len(rows) == before == 4, "a settled pool enqueues nothing"
    assert max(p["round"] for p in _payloads_of(rows)) == 2, (
        "no round 3 exists to be drawn as an all-bye round"
    )
    again = gc.advance_round(domain_id)
    assert again["status"] == gc.ROUND_COMPLETE, (
        "asking a finished tournament again is answered, not an error"
    )
    assert len(pending_rows(fresh_fabric_with_domain)) == 4

def test_a_campaign_can_stop_early_for_a_coarser_ordering(
    fresh_fabric_with_domain,
):
    """Stopping at 2 of 4 rounds gives less resolution and a complete, valid points table, never an error."""
    domain_id = _enqueued_wheel(count=9)
    _drain(fresh_fabric_with_domain)

    second = gc.advance_round(domain_id, rounds=2)
    assert second["status"] == gc.ROUND_DRAWN
    assert second["rounds_cap"] == 2 and second["rounds_full"] == 4
    assert second["last_round"] is True
    _drain(fresh_fabric_with_domain)

    done = gc.advance_round(domain_id)
    assert done["status"] == gc.ROUND_COMPLETE, (
        "the dial has a home of its own on the domain, so the cap survives an "
        "advance that does not repeat the flag"
    )
    assert done["rounds_cap"] == 2 and done["rounds_full"] == 4
    assert "coarser ordering" in done["reason"]

    table = swiss.standings(_pool_of(fresh_fabric_with_domain, domain_id))
    assert len(table) == 9, "stopping early leaves nobody out of the table"
    assert sum(s.points for s in table) == 24, (
        "eight decided matches at three points each: the coarse table is the "
        "same arithmetic, just less of it"
    )
    assert [s.points for s in table] == sorted(
        (s.points for s in table), reverse=True)
    assert sum(1 for s in table if s.played) == 9, (
        "the round-one bye played in round two: nine items, nobody idle twice"
    )
    assert sum(s.played for s in table) == 16 and sum(s.byes for s in table) == 2
    assert all(s.rank > 0 for s in table if s.played)

def test_a_pool_out_of_comparisons_reports_exhausted_not_finished(
    fresh_fabric_with_domain,
):
    """Three items hold three comparisons: under a cap of five the pool runs dry BEFORE the cap, which is terminal but not 'played every round it asked for'."""
    domain_id = _enqueued_wheel(count=3)
    assert _drain(fresh_fabric_with_domain) == 1

    for expected in (2, 3):
        drawn = gc.advance_round(domain_id, rounds=5)
        assert drawn["status"] == gc.ROUND_DRAWN
        assert drawn["round_drawn"] == expected and drawn["pairs_enqueued"] == 1
        assert _drain(fresh_fabric_with_domain) == 1

    out = gc.advance_round(domain_id)
    assert out["status"] == gc.ROUND_EXHAUSTED
    assert out["status"] in gc.TERMINAL_ROUND_STATUSES
    assert out["rounds_played"] == 3 and out["rounds_cap"] == 5
    assert out["pairs_enqueued"] == 0
    assert "out of comparisons" in out["reason"]
    assert "not stalled" in out["reason"]

    keys = [p["pair_key"] for p in _pending_payloads(fresh_fabric_with_domain)]
    assert len(keys) == len(set(keys)) == 3, (
        "every one of the three pairs was asked exactly once"
    )

def _write_from_another_connection_refused(fabric) -> bool:
    """True when an independent connection cannot write right now, i.e. somebody holds the write lock."""
    other = sqlite3.connect(str(fabric), timeout=0.05)
    try:
        other.execute(
            "UPDATE pending_judgement SET error_message='lock probe' "
            "WHERE id=(SELECT MIN(id) FROM pending_judgement)"
        )
        other.commit()
        return False
    except sqlite3.OperationalError as exc:
        return "locked" in str(exc)
    finally:
        other.close()

def _human_config_id(fabric) -> int:
    return one(fabric, "SELECT id FROM job_configuration WHERE rater_type='human' "
                       "AND status='active' LIMIT 1")[0]

def _raw_pending(fabric, domain_id, match_id, payload, status="done"):
    """Insert a queue row the way another writer would, bypassing the draw."""
    execute(
        fabric,
        "INSERT INTO pending_judgement(config_id, tournament_db_path, "
        "match_id, trace_payload, domain_id, status) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (_human_config_id(fabric), f"domain:{domain_id}", match_id,
         json.dumps(payload), domain_id, status),
    )

def test_a_pool_with_fewer_than_two_entrants_is_reported_not_crashed(
    fresh_fabric_with_domain,
):
    """rounds_total is 0 below two entrants and 0 is not a legal cap OVERRIDE; feeding the default through the override path raised ValueError."""
    domain_id, payloads = _wheel_domain(count=1)
    _raw_pending(fresh_fabric_with_domain, domain_id, 0,
                 {"round": 1, "label": "R1-1", "card_a": payloads[0],
                  "item_a": "solo", "byes": []})

    out = gc.advance_round(domain_id)
    assert out["status"] == gc.ROUND_COMPLETE
    assert out["rounds_cap"] == 0 and out["rounds_full"] == 0
    assert out["pairs_enqueued"] == 0
    assert "fewer than two entrants" in out["reason"]
    assert len(pending_rows(fresh_fabric_with_domain)) == 1, (
        "nothing is drawn for a pool with nobody to compare"
    )

def test_the_cap_is_sticky_the_moment_it_is_set_even_drawing_nothing(
    fresh_fabric_with_domain,
):
    """--rounds when the campaign is already there draws no round, so a dial persisted only by a draw was never written and the next flagless poll drew past it."""
    domain_id = _enqueued_wheel(count=9)
    _drain(fresh_fabric_with_domain)
    assert gc.advance_round(domain_id)["round_drawn"] == 2
    _drain(fresh_fabric_with_domain)

    done = gc.advance_round(domain_id, rounds=2)
    assert done["status"] == gc.ROUND_COMPLETE
    assert done["rounds_cap"] == 2 and done["rounds_full"] == 4

    poll = gc.advance_round(domain_id)
    assert poll["status"] == gc.ROUND_COMPLETE, (
        "the cap was set on a call that wrote no rows; a dial that only "
        "reaches disk inside a draw is lost there, and the next poll draws "
        "round 3 of a campaign that reported itself finished"
    )
    assert poll["rounds_cap"] == 2
    assert max(p["round"] for p in _pending_payloads(fresh_fabric_with_domain)) == 2

def test_subject_verdict_cannot_drive_pair_pool_results(
    fresh_fabric_with_domain,
):
    _enqueued_wheel(count=2)
    pending = pending_rows(fresh_fabric_with_domain)[0]
    resolve_pending([pending], verdict="discard-a")
    execute(
        fresh_fabric_with_domain,
        "UPDATE score SET name='judgement.subject.verdict' WHERE pending_id=?",
        (pending["id"],),
    )

    db = connect(fresh_fabric_with_domain)
    try:
        resolved = db.execute(
            "SELECT id,status,rating_id FROM pending_judgement WHERE id=?",
            (pending["id"],),
        ).fetchone()
        assert gc._verdict_for_pending(db, resolved) is None
    finally:
        db.close()


def test_a_discarded_item_takes_its_outstanding_rows_with_it(
    fresh_fabric_with_domain,
):
    """The withdrawal runs on the decision's own connection: the outstanding count gating the draw must see it, and a second connection would block on the lock this call holds."""
    domain_id = _enqueued_wheel(count=9)
    rows = pending_rows(fresh_fabric_with_domain, status="pending")
    ejected = json.loads(rows[0]["trace_payload"])["item_a"]
    resolve_pending(rows[:1], verdict="discard-a")
    resolve_pending(rows[1:], verdict="a-wins")

    stray = dict(json.loads(rows[0]["trace_payload"]), label="R1-stray")
    _raw_pending(fresh_fabric_with_domain, domain_id, 99, stray,
                 status="pending")

    out = gc.advance_round(domain_id)
    assert out["status"] == gc.ROUND_DRAWN
    assert out["discarded"] == [ejected]

    status, why = one(
        fresh_fabric_with_domain,
        "SELECT status, error_message FROM pending_judgement "
        "WHERE domain_id=? AND match_id=99", (domain_id,))
    assert status == "cancelled" and "discarded" in why, (
        "a judge who threw an item out keeps being shown it otherwise, and "
        "the row it sits in blocks every later advance"
    )

def _report_for_every_status(fabric, monkeypatch):
    reports = {}
    settled_id = _enqueued_wheel("shape-settled", 4)
    _drain(fabric)
    reports[gc.ROUND_DRAWN] = gc.advance_round(settled_id)
    _drain(fabric)
    reports[gc.ROUND_COMPLETE] = gc.advance_round(settled_id)

    dry_id = _enqueued_wheel("shape-dry", 3)
    _drain(fabric)
    for _ in range(2):
        gc.advance_round(dry_id, rounds=5)
        _drain(fabric)
    reports[gc.ROUND_EXHAUSTED] = gc.advance_round(dry_id)

    jam_id = _enqueued_wheel("shape-jam", 9)
    _drain(fabric)
    _jam_draws(monkeypatch)
    reports[gc.ROUND_STUCK] = gc.advance_round(jam_id)
    monkeypatch.undo()
    return reports

def test_stuck_is_neither_settled_nor_the_same_state_as_a_dry_pool(
    fresh_fabric_with_domain, monkeypatch,
):
    reports = _report_for_every_status(fresh_fabric_with_domain, monkeypatch)
    assert reports[gc.ROUND_COMPLETE]["settled"] is True
    assert reports[gc.ROUND_EXHAUSTED]["settled"] is True, (
        "out of comparisons means the standings are final"
    )
    assert reports[gc.ROUND_STUCK]["settled"] is False, (
        "a draw that seated no match while unjudged pairs remain is a pairing "
        "failure; reporting it settled says the tournament finished"
    )
    assert reports[gc.ROUND_STUCK]["last_round"] is False
    assert reports[gc.ROUND_DRAWN]["settled"] is False

    exits = {status: gc.ROUND_STATUS_EXIT_CODE[status]
             for status in reports}
    assert exits[gc.ROUND_COMPLETE] == 0
    assert exits[gc.ROUND_EXHAUSTED] != exits[
        gc.ROUND_STUCK], (
        "sharing exit 3 collapses a benign end into a broken one for whoever "
        "is polling the CLI"
    )


@pytest.mark.parametrize('decided', [False, True])
def test_regeneration_never_reasks_an_existing_pair(fresh_fabric_with_domain, decided):
    _make_inline_domain(items=[{'text': 'first'}, {'text': 'second'}])
    dspy.settings.configure(lm=_cards_lm(('A', 'body'), ('B', 'body'), ('A', 'body'), ('B', 'body')))
    assert gc.run('test-domain', seed=1).pairs_enqueued == 1
    rows = pending_rows(fresh_fabric_with_domain)
    if decided:
        resolve_pending(rows)
    before = query(fresh_fabric_with_domain, 'SELECT id,status,rating_id,trace_payload FROM pending_judgement ORDER BY id')
    scores = query(fresh_fabric_with_domain, 'SELECT * FROM score ORDER BY id')
    assert gc.run('test-domain', seed=2).pairs_enqueued == 0
    assert query(fresh_fabric_with_domain, 'SELECT id,status,rating_id,trace_payload FROM pending_judgement ORDER BY id') == before
    assert query(fresh_fabric_with_domain, 'SELECT * FROM score ORDER BY id') == scores
