"""Editing domains: description/corpus_source/prompts update the row in place; prompt edits push a new Langfuse version (same text = no new version); the name is immutable (it keys the Langfuse prompt names), so a rename is archive + create."""
import pytest

@pytest.fixture
def fresh_with_domain(fake_langfuse, monkeypatch, tmp_data_home):
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    fake_langfuse.enable("create_prompt")
    fake_langfuse.enable("list_prompts")
    fake_langfuse.enable("set_label")
    import importlib

    import judgement
    importlib.reload(judgement)
    judgement.init_db()

    from bin import domains, prompts
    prompts.push("card-generator:demo", "first-gen", labels=["production"])
    prompts.push("judge-instructions:demo", "first-judge", labels=["production"])
    domain_id = domains.create_domain(
        name="demo",
        description="initial description",
        corpus_source={"kind": "inline", "items": [{"text": "x"}]},
    )
    return {"langfuse": fake_langfuse, "domain_id": domain_id}

def test_update_description_only(fresh_with_domain):
    from bin import domains
    domains.update_domain("demo", description="new description")
    spec = domains.get_domain("demo")
    assert spec.description == "new description"
    assert spec.corpus_source["kind"] == "inline"

def test_update_corpus_source(fresh_with_domain):
    from bin import domains
    new_src = {"kind": "filesystem", "root": "/tmp", "glob": "*.md"}
    domains.update_domain("demo", corpus_source=new_src)
    spec = domains.get_domain("demo")
    assert spec.corpus_source == new_src

def test_update_unknown_domain_raises(fresh_with_domain):
    from bin import domains
    with pytest.raises(LookupError):
        domains.update_domain("nope", description="x")

def test_update_partial_keeps_other_fields(fresh_with_domain):
    from bin import domains
    domains.update_domain("demo", description="d2")
    spec = domains.get_domain("demo")
    assert spec.generator_prompt == "card-generator:demo"
    assert spec.judge_prompt == "judge-instructions:demo"

def _cli_edit(monkeypatch, description, generator, judge, items):
    """Run ``domain_builder_cli --edit`` on the demo domain; a non-zero exit fails."""
    from bin import domain_builder_cli

    monkeypatch.setattr("sys.argv", [
        "bin/domain_builder_cli.py", "--edit", "--name", "demo",
        "--description", description, "--generator-prompt", generator,
        "--judge-prompt", judge,
        "--corpus-spec", f'{{"kind":"inline","items":[{{"text":"{items}"}}]}}',
    ])
    try:
        domain_builder_cli.main()
    except SystemExit as e:
        assert e.code in (None, 0), f"CLI exited with {e.code}"

def test_cli_edit_subcommand_updates_prompts(fresh_with_domain, monkeypatch):
    from bin import domains, prompts

    _cli_edit(monkeypatch, "edited!", "edited-generator", "edited-judge", "y")

    spec = domains.get_domain("demo")
    assert spec.description == "edited!"
    assert spec.corpus_source["items"][0]["text"] == "y"

    cur_gen = prompts.get("card-generator:demo", label="production")
    cur_jud = prompts.get("judge-instructions:demo", label="production")
    assert cur_gen == "edited-generator"
    assert cur_jud == "edited-judge"
