
import dspy
import pytest

from tests.conftest import _scripted_lm

def _judge_prompt(fake_langfuse, monkeypatch, text="x"):
    fake_langfuse.add_prompt("judge-instructions", text=text, version=1,
                             labels=["production"])
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())

def _fresh_judgement(fake_langfuse, monkeypatch):
    """Reloaded ``judgement`` on a fresh db with the fake Langfuse wired in."""
    import importlib

    import judgement

    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    fake_langfuse.enable("create_prompt")
    fake_langfuse.enable("list_prompts")
    importlib.reload(judgement)
    judgement.init_db()
    return judgement

_PAIR = {"card_a": {"title": "A", "body": "a"}, "card_b": {"title": "B", "body": "b"}}

def test_forward_returns_named_fields(fake_langfuse, monkeypatch):
    _judge_prompt(fake_langfuse, monkeypatch)
    dspy.settings.configure(lm=_scripted_lm({
        "rationale": "Card A is more concrete.",
        "confidence": "high",
        "verdict": "a-wins-big",
    }))
    from bin.judges.match_judge import MatchJudge
    j = MatchJudge()
    result = j(
        card_a_title="Cyclomatic hotspot in handler.py",
        card_a_body="`process_request` has 14 branches; consider state machine.",
        card_a_source_ref="src/handler.py:20",
        card_b_title="README mentions Python 3.10",
        card_b_body="Could pin in pyproject.toml too.",
        card_b_source_ref="README.md:4",
    )
    assert result.verdict == "a-wins-big"
    assert result.confidence == "high"
    assert "concrete" in result.rationale

def test_forward_validates_verdict_against_rubric_enum(fake_langfuse, monkeypatch):
    _judge_prompt(fake_langfuse, monkeypatch)
    dspy.settings.configure(lm=_scripted_lm({
        "rationale": "?",
        "confidence": "mid",
        "verdict": "🤷",
    }))
    from bin.judges.match_judge import MatchJudge
    j = MatchJudge()
    with pytest.raises(ValueError, match="not in rubric enum"):
        j(card_a_title="t", card_a_body="b", card_b_title="t2", card_b_body="b2")
