"""Failure classes of bin/generators/card_gen.py, driven by scripted raw LM completions (text + finish_reason) or provider exceptions through the real dspy adapter stack: success | timeout | parse-error | truncation. A payload that parses after adapter repair but whose call exhausted the output budget must FAIL as truncation."""
import dspy
import litellm
import pytest

class _RawLM(dspy.LM):
    """Scripted raw completions: str (finish_reason 'stop'), (str, finish_reason), or an Exception to raise. ChatAdapter falls back to JSONAdapter on failure, so failure scenarios consume up to two items per predict call."""

    def __init__(self, script):
        super().__init__(model="raw-test", cache=False)
        self._script = list(script)
        self.calls = 0

    def forward(self, prompt=None, messages=None, **kwargs):
        self.calls += 1
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            text, finish_reason = item
        else:
            text, finish_reason = item, "stop"
        return litellm.ModelResponse(
            model="raw-test",
            choices=[dict(finish_reason=finish_reason, index=0,
                          message=dict(content=text, role="assistant"))],
            usage={"total_tokens": 1},
        )

GOOD = (
    "[[ ## cards ## ]]\n"
    '[{"title": "T1", "body": "B1"}]\n'
    "[[ ## completed ## ]]"
)
TRUNCATED_MIDFIELD = (
    "[[ ## cards ## ]]\n"
    '[{"title": "T1", "body": "B1"}, {"title": "T2", "bo'
)
TRUNCATED_REPAIRABLE = (
    "[[ ## cards ## ]]\n"
    '[{"title": "T1", "body": "B1"}'
)
GARBAGE = "Let me think about the corpus. It discusses pandas, so maybe..."

@pytest.fixture
def gen(fake_langfuse, monkeypatch):
    fake_langfuse.add_prompt(
        "card-generator:x", text="extract", version=1, labels=["production"]
    )
    monkeypatch.setattr(
        "bin.prompts._client_factory", lambda: fake_langfuse.as_client()
    )
    from bin.generators.card_gen import CardGen
    return CardGen(prompt_name="card-generator:x")

def _use(script):
    lm = _RawLM(script)
    dspy.settings.configure(lm=lm)
    return lm

def test_success_path_with_trailing_commentary(gen):
    """Commentary after a well-formed answer-first payload is ignored."""
    _use([GOOD + "\n\nSome trailing commentary about the cards."])
    result = gen(corpus_text="x")
    assert [c.title for c in result.cards] == ["T1"]

def test_timeout_is_classified_as_timeout(gen):
    from bin.generators.card_gen import CardGenError, CardGenTimeout
    _use([
        litellm.Timeout("request timed out", "raw-test", "openai"),
        litellm.Timeout("request timed out", "raw-test", "openai"),
    ])
    with pytest.raises(CardGenTimeout) as exc:
        gen(corpus_text="x")
    assert isinstance(exc.value, CardGenError)
    assert exc.value.failure_class == "timeout"

def test_malformed_output_is_classified_as_parse_error(gen):
    from bin.generators.card_gen import CardGenError, CardGenParseError
    _use([GARBAGE, GARBAGE])
    with pytest.raises(CardGenParseError) as exc:
        gen(corpus_text="x")
    assert isinstance(exc.value, CardGenError)
    assert exc.value.failure_class == "parse-error"

def test_budget_exhausted_unparseable_is_classified_as_truncation(gen):
    from bin.generators.card_gen import CardGenError, CardGenTruncation
    _use([
        (TRUNCATED_MIDFIELD, "length"),
        (TRUNCATED_MIDFIELD, "length"),
    ])
    with pytest.raises(CardGenTruncation) as exc:
        gen(corpus_text="x")
    assert isinstance(exc.value, CardGenError)
    assert exc.value.failure_class == "truncation"

def test_truncated_but_repairable_payload_is_never_silently_repaired(gen):
    """dspy's JSON adapter can 'fix' a payload missing only its closing bracket; when the winning call hit the token limit the item must still fail as truncation."""
    from bin.generators.card_gen import CardGenTruncation
    _use([
        (TRUNCATED_REPAIRABLE, "length"),
        (TRUNCATED_REPAIRABLE, "length"),
    ])
    with pytest.raises(CardGenTruncation):
        gen(corpus_text="x")

def test_truncated_attempt_then_clean_json_fallback_succeeds(gen):
    """Only the winning call's finish_reason matters: a truncated ChatAdapter attempt then a clean JSONAdapter fallback is a success."""
    _use([
        (TRUNCATED_MIDFIELD, "length"),
        ('{"cards": [{"title": "T1", "body": "B1"}]}', "stop"),
    ])
    result = gen(corpus_text="x")
    assert [c.title for c in result.cards] == ["T1"]

def test_invalid_card_item_fails_as_parse_error_not_silent_drop(gen):
    from bin.generators.card_gen import CardGenParseError
    bad = (
        "[[ ## cards ## ]]\n"
        '[{"title": "ok", "body": "fine"}, {"title": "missing body"}]\n'
        "[[ ## completed ## ]]"
    )
    _use([bad, bad])
    with pytest.raises(CardGenParseError):
        gen(corpus_text="x")
