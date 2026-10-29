import dspy
import pytest

from tests.conftest import _scripted_lm

@pytest.fixture
def builder_prompt(fake_langfuse, monkeypatch):
    fake_langfuse.add_prompt(
        "domain-builder",
        text="You design new card-prioritization domains. Given a description, draft prompts.",
        version=1,
        labels=["production"],
    )
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    return fake_langfuse

def _draft(domain_name, generator_prompt="g", judge_prompt="j", **draft_kw):
    """Draft through a DomainBuilder whose LM returns the given fields."""
    dspy.settings.configure(lm=_scripted_lm({
        "domain_name": domain_name,
        "generator_prompt": generator_prompt,
        "judge_prompt": judge_prompt,
    }))
    from bin.generators.builder import DomainBuilder
    draft_kw = {"description": "x", "corpus_kind": "inline", "corpus_samples": [], **draft_kw}
    return DomainBuilder().draft(**draft_kw)

def test_draft_returns_drafted_fields(builder_prompt):
    draft = _draft(
        "memory-extraction",
        "Given a chat message, extract durable memories as Cards…",
        "Given two memory cards, pick the more durable one…",
        description="Extract durable memories from chat archives",
        corpus_kind="sqlite",
        corpus_samples=[
            {"text": "user prefers Nix over pip"},
            {"text": "macOS aarch64-darwin dev box"},
            {"text": "..."},
        ],
    )
    assert draft.domain_name == "memory-extraction"
    assert "memories" in draft.generator_prompt.lower()
    assert "two memory cards" in draft.judge_prompt.lower()

def test_draft_normalizes_domain_name(builder_prompt):
    """LLMs return Title Case or 'My Domain Name'; normalized to lowercase-hyphenated."""
    assert _draft("Memory Extraction!!!").domain_name == "memory-extraction"

def test_draft_caps_domain_name_length(builder_prompt):
    assert len(_draft("a" * 200).domain_name) <= 64

def _load_cli_module():
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "domain_builder_cli_under_test", root / "bin" / "domain_builder_cli.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
