import dspy
import pytest

from tests.conftest import _scripted_lm

def test_card_model_validates_required_fields():
    from bin.generators.card_gen import Card
    Card(title="t", body="b")
    with pytest.raises(Exception):
        Card(body="b")
    with pytest.raises(Exception):
        Card(title="t")

def test_card_optional_source_ref():
    from bin.generators.card_gen import Card
    c = Card(title="t", body="b", source_ref="path:42")
    assert c.source_ref == "path:42"
    c2 = Card(title="t", body="b")
    assert c2.source_ref is None

def _gen(fake_langfuse, monkeypatch, name="card-generator:x", text="extract"):
    """A CardGen over one production prompt in the fake Langfuse."""
    fake_langfuse.add_prompt(name, text=text, version=1, labels=["production"])
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    from bin.generators.card_gen import CardGen
    return CardGen(prompt_name=name)

def test_card_gen_forward_returns_cards_list(fake_langfuse, monkeypatch):
    dspy.settings.configure(lm=_scripted_lm({
        "cards": [
            {"title": "Card one", "body": "First finding", "source_ref": "file:1"},
            {"title": "Card two", "body": "Second finding"},
        ],
    }))
    from bin.generators.card_gen import Card
    result = _gen(fake_langfuse, monkeypatch)(corpus_text="some corpus content")
    assert isinstance(result.cards, list)
    assert len(result.cards) == 2
    assert all(isinstance(c, Card) for c in result.cards)
    assert result.cards[0].title == "Card one"
    assert result.cards[1].source_ref is None

def test_card_gen_coerces_dict_items(fake_langfuse, monkeypatch):
    """Older adapters hand back plain dicts; forward() coerces them into Card models."""
    dspy.settings.configure(lm=_scripted_lm({
        "cards": [
            {"title": "valid", "body": "ok"},
            {"title": "another", "body": "fine", "source_ref": "x:1"},
        ],
    }))
    from bin.generators.card_gen import Card
    result = _gen(fake_langfuse, monkeypatch)(corpus_text="x")
    titles = [c.title for c in result.cards]
    assert titles == ["valid", "another"]
    assert all(isinstance(c, Card) for c in result.cards)

def test_card_gen_empty_returns_empty_list(fake_langfuse, monkeypatch):
    dspy.settings.configure(lm=_scripted_lm({"cards": []}))
    result = _gen(fake_langfuse, monkeypatch)(corpus_text="nothing interesting")
    assert result.cards == []
