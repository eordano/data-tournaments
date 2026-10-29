import pytest

@pytest.fixture
def fresh_fabric(fake_langfuse, monkeypatch, tmp_data_home):
    monkeypatch.setattr("bin.prompts._client_factory", lambda: fake_langfuse.as_client())
    fake_langfuse.enable("create_prompt")
    fake_langfuse.enable("list_prompts")
    fake_langfuse.enable("set_label")
    import importlib

    import judgement
    importlib.reload(judgement)
    judgement.init_db()
    return tmp_data_home / "judgements.db"

def test_list_domains_returns_only_active(fresh_fabric):
    from bin import domains
    domains.create_domain(name="a", description="", corpus_source={"kind": "inline", "items": []})
    domains.create_domain(name="b", description="", corpus_source={"kind": "inline", "items": []})
    domains.archive_domain("a")
    rows = domains.list_domains()
    names = {r.name for r in rows}
    assert names == {"b"}

def test_archive_domain_flips_status(fresh_fabric):
    from bin import domains
    domains.create_domain(name="x", description="", corpus_source={"kind": "inline", "items": []})
    domains.archive_domain("x")
    spec = domains.get_domain("x")
    assert spec.status == "archived"

def test_get_domain_missing_raises_lookup_error(fresh_fabric):
    from bin import domains
    with pytest.raises(LookupError):
        domains.get_domain("does-not-exist")
