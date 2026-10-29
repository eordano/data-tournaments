"""bin/llm_config.py defaults and env overrides. Every test scrubs the env vars first: the suite must pass on a machine exporting OPENROUTER_API_KEY / LLM_* for real work."""
from __future__ import annotations

import pytest

from bin import llm_config

ALL_VARS = (
    "OPENROUTER_API_KEY",
    "LLM_BASE_URL",
    "LLM_TRANSPORT_PROVIDER_BASE_URL",
    "LLM_TRANSPORT_ID",
    "LLM_KEYLESS_BASE_URLS",
    "LLM_PROVIDER_BASE_URL",
    "LLM_PROVIDER_MODEL",
    "LLM_TRANSPORT_BASE_URL",
    "LLM_HJKL_API_KEY",
    "LLM_MODEL",
    "OPTIMIZER_MODEL",
    "CURATOR_MODEL",
    "LLM_TIMEOUT_SECONDS",
    "LLM_NUM_RETRIES",
    "GENERATOR_MODEL",
    "GENERATOR_MAX_TOKENS",
    "GENERATOR_TIMEOUT_SECONDS",
    "GENERATOR_NUM_RETRIES",
    "OPTIMIZER_MIN_VALIDATION",
    "OPTIMIZER_MIN_HOLDOUT",
    "OPTIMIZER_CONTEXT_CHAR_BUDGET",
)

@pytest.fixture(autouse=True)
def scrub_env(monkeypatch):
    for var in ALL_VARS:
        monkeypatch.delenv(var, raising=False)

def _role(model=None, **kw):
    return llm_config.role_lm_config(model, temperature=0.0, **kw)

def test_generator_timeout_falls_back_to_llm_timeout(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "90")
    assert llm_config.generator_config().timeout == 90.0

def test_generator_specific_timeout_wins(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "90")
    monkeypatch.setenv("GENERATOR_TIMEOUT_SECONDS", "12.5")
    assert llm_config.generator_config().timeout == 12.5

def test_generator_env_overrides(monkeypatch):
    monkeypatch.setenv("GENERATOR_MODEL", "z-ai/glm-5.2")
    monkeypatch.setenv("GENERATOR_MAX_TOKENS", "1024")
    monkeypatch.setenv("GENERATOR_NUM_RETRIES", "1")
    cfg = llm_config.generator_config()
    assert cfg.model == "z-ai/glm-5.2"
    assert cfg.max_tokens == 1024
    assert cfg.num_retries == 1

def test_judge_config_model_argument():
    assert llm_config.judge_config("anthropic/claude-opus-5").model == "anthropic/claude-opus-5"

def test_worker_generation_and_judge_share_keyless_loopback_relay(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:8902/v1")
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "http://127.0.0.1:8902/v1")
    monkeypatch.setenv("LLM_PROVIDER_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_PROVIDER_MODEL", "llm-default")
    monkeypatch.setenv("LLM_MODEL", "llm-default")
    monkeypatch.setenv("GENERATOR_MODEL", "llm-default")
    monkeypatch.setenv("GENERATOR_MAX_TOKENS", "65536")
    monkeypatch.setenv("GENERATOR_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("GENERATOR_NUM_RETRIES", "0")

    generation = llm_config.generator_config()
    generation_lm = llm_config.role_lm_config(
        generation.model,
        temperature=generation.temperature,
        max_tokens=generation.max_tokens,
        timeout=generation.timeout,
        num_retries=generation.num_retries,
    )
    judge = llm_config.judge_config()

    assert generation_lm.base_url == "http://127.0.0.1:8902/v1"
    assert judge.base_url == "https://llm.example.com/v1"
    assert generation_lm.model == judge.model == "llm-default"
    assert generation_lm.api_key == "none"
    assert judge.api_key_env == "LLM_HJKL_API_KEY"
    assert generation_lm.max_tokens == 65536


def test_judge_persists_canonical_provider_not_local_transport(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:8902/v1")
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "http://127.0.0.1:8902/v1")
    monkeypatch.setenv("LLM_MODEL", "llm-default")
    monkeypatch.setenv("LLM_PROVIDER_BASE_URL", "https://llm.example.com/v1/")
    monkeypatch.setenv("LLM_PROVIDER_MODEL", "llm-default")
    judge = llm_config.judge_config()
    assert judge.base_url == "https://llm.example.com/v1"
    assert judge.model == "llm-default"
    assert judge.api_key_env == "LLM_HJKL_API_KEY"


def test_judge_preserves_explicit_openrouter_ui_configuration(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    judge = llm_config.judge_config()
    assert judge.model == llm_config.FRONTIER_OPENROUTER_MODELS[0]
    assert judge.base_url == llm_config.OPENROUTER_BASE_URL
    assert judge.api_key_env == "OPENROUTER_API_KEY"


def test_generation_and_judge_never_send_openrouter_key_to_custom_origin(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:8902/v1")
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "http://127.0.0.1:8902/v1")
    assert _role().api_key == "none"
    assert llm_config.judge_config().api_key_env == ""


def test_decent_origin_uses_only_hjkl_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("LLM_HJKL_API_KEY", "hjkl-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://LLM.EXAMPLE.COM:443/v1/")
    assert _role().api_key == "hjkl-key"


def test_openrouter_origin_uses_only_openrouter_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("LLM_HJKL_API_KEY", "hjkl-key")
    monkeypatch.setenv("LLM_BASE_URL", f"{llm_config.OPENROUTER_BASE_URL}/")
    assert _role().api_key == "sk-or-test"
    assert llm_config.judge_config().api_key_env == "OPENROUTER_API_KEY"


def test_openrouter_origin_normalizes_case_and_default_port(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("LLM_HJKL_API_KEY", "must-not-cross")
    monkeypatch.setenv("LLM_BASE_URL", "https://OPENROUTER.AI:443/api/v1/")
    assert _role().base_url == llm_config.OPENROUTER_BASE_URL
    assert _role().api_key == "sk-or-test"


def test_default_model_follows_provider_not_unrelated_key(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-select-model")
    monkeypatch.setenv("LLM_BASE_URL", llm_config.hjkl_base_url())
    assert _role().model == "llm-default"
    assert llm_config.optimizer_lm_config("reflection").model == "llm-default"


def test_unknown_origin_fails_closed_unless_explicitly_keyless(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test/v1")
    with pytest.raises(ValueError, match="not an authorized endpoint"):
        _role()
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "https://EXAMPLE.test:443/v1/")
    cfg = _role()
    assert cfg.base_url == "https://example.test/v1"
    assert cfg.api_key == "none"


@pytest.mark.parametrize(
    "value",
    (
        "https://user@openrouter.ai/api/v1",
        "https://openrouter.ai/api/v1/../private",
        "https://openrouter.ai/api/v1/%2e%2e/private",
        "https://openrouter.ai/api/v1?x=1",
    ),
)
def test_credential_origins_reject_ambiguous_urls(monkeypatch, value):
    monkeypatch.setenv("LLM_BASE_URL", value)
    with pytest.raises(ValueError):
        _role()

def test_role_base_url_override_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.test/v1/")
    monkeypatch.setenv("LLM_KEYLESS_BASE_URLS", "https://example.test/v1")
    assert _role().base_url == "https://example.test/v1"

def test_role_bounds_env_overrides(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "17")
    monkeypatch.setenv("LLM_NUM_RETRIES", "5")
    cfg = _role()
    assert cfg.timeout == 17.0
    assert cfg.num_retries == 5

def test_role_explicit_bounds_beat_env(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "17")
    monkeypatch.setenv("LLM_NUM_RETRIES", "5")
    cfg = _role(timeout=3.0, num_retries=0)
    assert cfg.timeout == 3.0
    assert cfg.num_retries == 0

def test_role_llm_model_env(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "custom-model")
    assert _role().model == "custom-model"

def test_role_explicit_model_beats_env(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "custom-model")
    assert _role("explicit").model == "explicit"

def test_optimizer_role_env_vars_do_not_leak_across_roles(monkeypatch):
    monkeypatch.setenv("OPTIMIZER_MODEL", "reflect-beta")
    monkeypatch.setenv("CURATOR_MODEL", "curate-gamma")
    assert llm_config.optimizer_lm_config("reflection").model == "reflect-beta"
    assert llm_config.optimizer_lm_config("curator").model == "curate-gamma"
    assert llm_config.optimizer_lm_config("judge").model == "llm-default"

def test_optimizer_explicit_model_beats_role_env(monkeypatch):
    monkeypatch.setenv("OPTIMIZER_MODEL", "reflect-beta")
    assert llm_config.optimizer_lm_config("reflection", "explicit").model == "explicit"

def test_optimizer_unknown_role_raises():
    with pytest.raises(ValueError):
        llm_config.optimizer_lm_config("nonsense")

def test_optimizer_gate_overrides(monkeypatch):
    monkeypatch.setenv("OPTIMIZER_MIN_VALIDATION", "1")
    monkeypatch.setenv("OPTIMIZER_MIN_HOLDOUT", "3")
    monkeypatch.setenv("OPTIMIZER_CONTEXT_CHAR_BUDGET", "1000")
    assert llm_config.optimizer_min_validation() == 1
    assert llm_config.optimizer_min_holdout() == 3
    assert llm_config.optimizer_context_char_budget() == 1000
