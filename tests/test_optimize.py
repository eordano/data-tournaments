import json
import sqlite3
import uuid

import dspy
import pytest

from tests.conftest import make_evaluation_summary

def _seed_human_judgements(fabric_path, n: int, domain_name=None):
    """Create `n` done human-judgement rows in the fabric for the seeded rubric."""
    db = sqlite3.connect(str(fabric_path))
    cfg_id = db.execute(
        "SELECT id FROM job_configuration WHERE rater_type='human'"
    ).fetchone()[0]
    tpl_id = db.execute(
        "SELECT template_id FROM job_configuration WHERE id=?", (cfg_id,)
    ).fetchone()[0]
    domain_id = None
    if domain_name is not None:
        domain_id = db.execute(
            "INSERT INTO domain(name, description, generator_prompt, judge_prompt, corpus_source) "
            "VALUES (?, '', ?, ?, '{\"kind\":\"inline\",\"items\":[]}')",
            (
                domain_name,
                f"card-generator:{domain_name}",
                f"judge-instructions:{domain_name}",
            ),
        ).lastrowid
    verdicts = ["a-wins-big", "b-wins-big", "tie", "a-wins", "b-wins"]
    for i in range(n):
        v = verdicts[i % len(verdicts)]
        rid = str(uuid.uuid4())
        payload = {
            "card_a": {"title": f"A{i}", "body": f"body of card A #{i}"},
            "card_b": {"title": f"B{i}", "body": f"body of card B #{i}"},
        }
        pending_id = db.execute(
            "INSERT INTO pending_judgement(config_id, tournament_db_path, "
            "match_id, trace_payload, status, rating_id, completed_at, domain_id) "
            "VALUES (?, '/synth.db', ?, ?, 'done', ?, datetime('now'), ?)",
            (cfg_id, i, json.dumps(payload), rid, domain_id),
        ).lastrowid
        for name, val in [("judgement.verdict", v), ("judgement.confidence", "high")]:
            db.execute(
                "INSERT INTO score(rating_id, pending_id, template_id, "
                " rubric_version, name, data_type, value, metadata, "
                " tournament_db_path, match_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (rid, pending_id, tpl_id, 1, name, "CATEGORICAL", val,
                 json.dumps({"rater": {"type": "human", "userId": "tester"}}),
                 "/synth.db", i),
            )
    db.commit()
    db.close()

@pytest.fixture
def seeded_fabric(fake_langfuse, monkeypatch, tmp_data_home):
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    fake_langfuse.enable("create_prompt")
    fake_langfuse.enable("list_prompts")
    fake_langfuse.enable("set_label")
    import importlib

    import judgement
    importlib.reload(judgement)
    judgement.init_db()
    return tmp_data_home / "judgements.db"

def test_load_trainset_filters_to_human_only(seeded_fabric):
    _seed_human_judgements(seeded_fabric, n=3)
    from bin.optimize import load_trainset
    trainset = load_trainset(rubric="pair-wheel-v2")
    assert len(trainset) == 3
    for ex in trainset:
        assert hasattr(ex, "verdict")
        assert hasattr(ex, "card_a_title")

def test_load_trainset_scopes_category_specific_examples_by_domain(seeded_fabric):
    _seed_human_judgements(seeded_fabric, n=2, domain_name="security-review")
    _seed_human_judgements(seeded_fabric, n=3, domain_name="style-review")

    from bin.optimize import load_trainset

    security = load_trainset(
        rubric="pair-wheel-v2", domain="security-review"
    )
    style = load_trainset(rubric="pair-wheel-v2", domain="style-review")

    assert len(security) == 2
    assert len(style) == 3

def test_partition_examples_is_reproducible_and_leakage_free(seeded_fabric):
    _seed_human_judgements(seeded_fabric, n=9)
    from bin.optimize import load_trainset, partition_examples

    examples = load_trainset()
    first = partition_examples(examples, seed=17)
    second = partition_examples(examples, seed=17)
    first_ids = [[item.example_id for item in split] for split in (first.train, first.validation, first.holdout)]
    second_ids = [[item.example_id for item in split] for split in (second.train, second.validation, second.holdout)]

    assert first_ids == second_ids
    fingerprints = [
        {item.example_fingerprint for item in split}
        for split in (first.train, first.validation, first.holdout)
    ]
    assert fingerprints[0].isdisjoint(fingerprints[1])
    assert fingerprints[0].isdisjoint(fingerprints[2])
    assert fingerprints[1].isdisjoint(fingerprints[2])

def test_metric_exact_match_returns_one():
    from bin.optimize import verdict_match_metric
    ex = dspy.Example(verdict="a-wins-big").with_inputs("card_a_title")
    pred = type("P", (), {"verdict": "a-wins-big"})()
    result = verdict_match_metric(ex, pred, trace=None)
    assert result.score == 1.0
    assert "exactly matches" in result.feedback

def test_metric_opposite_sides_returns_zero():
    from bin.optimize import verdict_match_metric
    ex = dspy.Example(verdict="a-wins-big").with_inputs("card_a_title")
    pred = type("P", (), {"verdict": "b-wins-big"})()
    result = verdict_match_metric(ex, pred, trace=None)
    assert result.score == 0.0
    assert "direction is wrong" in result.feedback

def test_metric_tie_has_no_strength_variant_so_only_an_exact_tie_scores():
    """One tie replaced both-strong/both-weak, so the tie bucket holds a single label: exact match or nothing."""
    from bin.optimize import VERDICTS, verdict_match_metric

    assert {v for v in VERDICTS if v.startswith("tie")} == {"tie"}
    ex = dspy.Example(verdict="tie").with_inputs("card_a_title")
    assert verdict_match_metric(
        ex, type("P", (), {"verdict": "tie"})(), trace=None).score == 1.0
    assert verdict_match_metric(
        ex, type("P", (), {"verdict": "a-wins"})(), trace=None).score == 0.0

class _StubCompiled:
    """Mimics a compiled-by-GEPA DSPy module just enough to extract its prompt."""
    def __init__(self, instructions):
        seed_sig = type("Sig", (), {"instructions": "SEED instructions"})()
        optimized_sig = type("Sig", (), {"instructions": instructions})()
        predictor = type("P", (), {"signature": optimized_sig})()
        self.signature = seed_sig
        self.predictor = predictor

def _stub_pipeline_with_scores(monkeypatch, baseline_score, candidate_score,
                               optimized="EVOLVED"):
    scores = iter([baseline_score, candidate_score])
    monkeypatch.setattr(
        "bin.optimize._compile_with_gepa",
        lambda program, trainset, metric, **kw: _StubCompiled(optimized),
    )
    monkeypatch.setattr(
        "bin.optimize._curate_context",
        lambda seed, evolved, evidence, lm, **kw: (
            seed + "\n\nCURATED " + evolved,
            {"added": 1, "removed": 0, "reinforced": 0, "weakened": 0},
            [{"section": "strategy", "content": "A detailed reusable lesson for tests."}],
        ),
    )
    monkeypatch.setattr(
        "bin.optimize._evaluate_program",
        lambda program, examples: make_evaluation_summary(examples, next(scores)),
    )

def _stub_successful_pipeline(monkeypatch, optimized="BETTER instructions for the judge"):
    _stub_pipeline_with_scores(monkeypatch, 0.0, 1.0, optimized=optimized)

def _allow_tiny_eval_sets(monkeypatch):
    """Tests seeding <7 examples opt out of the default 2/2 evidence gate."""
    monkeypatch.setenv("OPTIMIZER_MIN_VALIDATION", "1")
    monkeypatch.setenv("OPTIMIZER_MIN_HOLDOUT", "1")

def test_margin_resolution_floor_names_the_holdout_the_margin_needs():
    from bin.optimize import margin_resolution_floor

    assert margin_resolution_floor(0.01) == 100
    assert margin_resolution_floor(0.05) == 20
    assert margin_resolution_floor(0.5) == 2
    assert margin_resolution_floor(0.0) == 0

def test_margin_policy_reports_which_bound_binds():
    from bin.optimize import margin_policy

    thin = margin_policy(min_improvement=0.01, source="default", holdout_size=4)
    assert thin["resolution_floor_examples"] == 100
    assert thin["holdout_resolution"] == 0.25
    assert thin["effective_min_improvement"] == 0.25
    assert thin["binding"] == "holdout-resolution"

    thick = margin_policy(min_improvement=0.2, source="caller", holdout_size=200)
    assert thick["effective_min_improvement"] == 0.2
    assert thick["binding"] == "configured-margin"

def test_margin_records_the_conjunct_that_decided_a_regression(seeded_fabric, monkeypatch):
    _seed_human_judgements(seeded_fabric, n=5)
    _allow_tiny_eval_sets(monkeypatch)
    _stub_pipeline_with_scores(monkeypatch, 1.0, 0.0)
    from bin import optimize

    result = optimize.run(rubric="pair-wheel-v2", min_trainset=3, auto="light")
    assert result.accepted is False
    assert result.decision == "regression"
    assert result.deciding_conjunct == "exact_accuracy"
    assert result.conjuncts["improvement_margin"] is False
    assert result.candidate_version is None

def test_margin_below_one_holdout_example_is_insufficient_evidence(seeded_fabric, monkeypatch, capsys):
    """0.02 clears min_improvement=0.01 but a 1-example holdout cannot resolve finer than 1.0: unmeasurable, not small."""
    _seed_human_judgements(seeded_fabric, n=5)
    _allow_tiny_eval_sets(monkeypatch)
    _stub_pipeline_with_scores(monkeypatch, 0.50, 0.52)
    from bin import optimize

    result = optimize.run(rubric="pair-wheel-v2", min_trainset=3, auto="light")
    assert result.improvement == pytest.approx(0.02)
    assert result.improvement >= result.margin["min_improvement"]
    assert result.holdout_size < result.margin["resolution_floor_examples"]
    assert result.decision == "insufficient-evidence"
    assert result.accepted is False
    assert result.candidate_version is None
    assert result.deciding_conjunct == "improvement_margin"
    assert result.margin["measurable"] is False
    assert "insufficient evidence, not a small win" in capsys.readouterr().out
