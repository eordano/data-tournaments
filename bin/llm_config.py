"""Single source of truth for LLM/generation environment configuration.

Every env var shaping an LLM request is read here at call time (never at import time).
Callers (bin/generate_cards.py, bin/judgement.py, bin/optimize.py) use the typed
accessors instead of ``os.environ``.

Provider / credentials (``role_lm_config``):

``OPENROUTER_API_KEY``
    No default. When set: default base URL becomes OpenRouter, default panel becomes
    ``FRONTIER_OPENROUTER_MODELS``, and it is used only for the exact OpenRouter origin.
``LLM_BASE_URL``
    Default ``https://openrouter.ai/api/v1`` when ``OPENROUTER_API_KEY`` is non-empty, else
    ``LLM_HJKL_BASE_URL``. The model default follows this selected provider,
    not which unrelated credentials happen to be present.
``LLM_HJKL_BASE_URL``
    Default ``https://llm.example.com/v1``. The operator's own OpenAI-compatible gateway,
    the only endpoint ``LLM_HJKL_API_KEY`` is sent to.
``LLM_HJKL_API_KEY``
    Default unset. Used only for the exact ``LLM_HJKL_BASE_URL`` endpoint.
    It is never sent to an arbitrary non-OpenRouter origin.
``LLM_KEYLESS_BASE_URLS``
    Optional comma-separated exact endpoint allowlist for intentionally keyless local
    transports. Unknown endpoints fail closed unless listed here.
``LLM_PROVIDER_BASE_URL`` / ``LLM_PROVIDER_MODEL``
    Optional canonical provider identity stored with queued judge work. A local relay may
    differ as transport, but cannot rewrite this provenance.
``LLM_TRANSPORT_BASE_URL``
    Optional execution-only transport used by the judge runner after it proves the
    asserted provider matches the queued provider. It is never persisted as provider identity.

Model selection (explicit function argument always wins); default is
``FRONTIER_OPENROUTER_MODELS[i]`` only for the canonical OpenRouter endpoint, else
``llm-default``:

``LLM_MODEL``        judge/generator role (i=0).
``OPTIMIZER_MODEL``  reflection role (i=1).
``CURATOR_MODEL``    curator role (i=2).

Optimizer-role request bounds (judge / reflection / curator):

``LLM_TIMEOUT_SECONDS``
    Default ``300`` (float); sized so a full 16K-token reply does not time out.
``LLM_NUM_RETRIES``
    Default ``2`` (int).

Role-fixed (not env): judge temperature ``0.0``, no max_tokens in the role table
(``bin/optimize.py`` ``_build_lm`` applies ``16000``); reflection ``1.0`` / ``16000``;
curator ``0.2`` / ``16000``.

Card generation (``generator_config``):

``GENERATOR_MODEL``
    Default unset -> judge-role chain (``LLM_MODEL``, then panel default).
``GENERATOR_MAX_TOKENS``
    Default ``16384`` (int); reasoning models spend most of the budget on hidden analysis,
    so a small ceiling becomes truncation failures. Use e.g. ``4096`` for cheap models.
``GENERATOR_TIMEOUT_SECONDS``
    Precedence: ``GENERATOR_TIMEOUT_SECONDS`` > ``LLM_TIMEOUT_SECONDS`` > ``180``.
``GENERATOR_NUM_RETRIES``
    Default ``0`` (int): fail fast; the corpus loop records the error and continues.
``GENERATOR_MAX_ITEMS``
    Default ``50`` (int); per-run corpus budget when no explicit ``--limit``.

Judge queue seed (``judge_config``) resolves model/base URL through the same
role environment as generation. The API-key *name* is stored, never its value:
``OPENROUTER_API_KEY`` only for the OpenRouter origin when that credential is
present; ``LLM_HJKL_API_KEY`` only for the exact ``LLM_HJKL_BASE_URL`` endpoint. Unknown
providers must be explicitly keyless-allowlisted. Temperature remains ``0.0``,
timeout_seconds ``180``, num_retries ``1``.

Optimizer gates (``bin/optimize.py``):

``OPTIMIZER_MIN_VALIDATION``     Default ``2`` (int); minimum validation examples for GEPA.
``OPTIMIZER_MIN_HOLDOUT``        Default ``2`` (int); minimum holdout examples for GEPA.
``OPTIMIZER_CONTEXT_CHAR_BUDGET`` Default ``48000`` (int); max curated-prompt characters.

Precedence: explicit argument > role-specific env var > generic env var > default.
``bin/judgement.py`` loads ``.env`` on import WITHOUT overriding set variables, so the real
environment wins over ``.env``.
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from urllib.parse import unquote, urlsplit

FRONTIER_OPENROUTER_MODELS = (
    "moonshotai/kimi-k3",
    "z-ai/glm-5.2",
    "anthropic/claude-opus-5",
)

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_HJKL_BASE_URL = "https://llm.example.com/v1"


def canonical_base_url(value: str) -> str:
    """Canonicalize a URL for exact credential-origin comparisons."""
    if not value or value != value.strip() or any(ord(char) < 33 for char in value):
        raise ValueError("LLM base URL must not contain whitespace or control bytes")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("LLM base URL has an invalid port") from exc
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("LLM base URL must be one http(s) endpoint without credentials")
    decoded_path = unquote(parsed.path)
    if any(segment in {".", ".."} for segment in decoded_path.split("/")):
        raise ValueError("LLM base URL must not contain dot path segments")
    path = parsed.path.rstrip("/")
    if path and not path.startswith("/"):
        raise ValueError("LLM base URL path must be absolute")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = (scheme == "https" and port in (None, 443)) or (
        scheme == "http" and port in (None, 80)
    )
    authority = host if default_port else f"{host}:{port}"
    return f"{scheme}://{authority}{path}"


def hjkl_base_url() -> str:
    """The operator gateway (``LLM_HJKL_BASE_URL``); credential authority is this exact endpoint."""
    return canonical_base_url(os.environ.get("LLM_HJKL_BASE_URL", "").strip() or DEFAULT_HJKL_BASE_URL)


def api_key_env_for_base(value: str) -> str | None:
    """Return the sole credential name authorized for a canonical endpoint."""
    base_url = canonical_base_url(value)
    if base_url == OPENROUTER_BASE_URL:
        return "OPENROUTER_API_KEY"
    if base_url == hjkl_base_url():
        return "LLM_HJKL_API_KEY"
    return None


def keyless_base_urls() -> frozenset[str]:
    """Canonical endpoints explicitly authorized to receive keyless requests."""
    raw = os.environ.get("LLM_KEYLESS_BASE_URLS", "").strip()
    if not raw:
        return frozenset()
    values: set[str] = set()
    for item in raw.split(","):
        if not item.strip():
            raise ValueError("LLM_KEYLESS_BASE_URLS contains an empty endpoint")
        values.add(canonical_base_url(item.strip()))
    return frozenset(values)


def allowed_base_url(value: str) -> str:
    """Return a canonical credential-bound or explicitly keyless endpoint."""
    base_url = canonical_base_url(value)
    if api_key_env_for_base(base_url) or base_url in keyless_base_urls():
        return base_url
    raise ValueError(f"LLM base URL is not an authorized endpoint: {base_url}")


def _selected_base_url() -> str:
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "")
    return allowed_base_url(
        os.environ.get("LLM_BASE_URL")
        or (OPENROUTER_BASE_URL if openrouter_key else hjkl_base_url())
    )


def default_model(index: int, *, base_url: str | None = None) -> str:
    """Panel model for OpenRouter; provider-neutral default everywhere else."""
    selected = (
        allowed_base_url(base_url) if base_url is not None else _selected_base_url()
    )
    return FRONTIER_OPENROUTER_MODELS[index] if selected == OPENROUTER_BASE_URL else "llm-default"

@dataclass(frozen=True)
class LMConfig:
    """Resolved parameters for one dspy.LM construction."""

    model: str
    base_url: str
    api_key: str
    temperature: float
    timeout: float
    num_retries: int
    max_tokens: int | None = None

def optimizer_concurrency() -> int:
    return max(1, int(os.environ.get("OPTIMIZER_NUM_THREADS", "1")))

def optimizer_max_tokens() -> int:
    return int(os.environ.get("OPTIMIZER_MAX_TOKENS", "16000"))

_OPTIMIZER_ROLES = {
    "judge": ("LLM_MODEL", 0, 0.0, None),
    "reflection": ("OPTIMIZER_MODEL", 1, 1.0, optimizer_max_tokens),
    "curator": ("CURATOR_MODEL", 2, 0.2, optimizer_max_tokens),
}

def role_lm_config(
    model: str | None = None,
    *,
    temperature: float,
    max_tokens: int | None = None,
    timeout: float | None = None,
    num_retries: int | None = None,
) -> LMConfig:
    """Explicit arguments win; bounds fall back to LLM_TIMEOUT_SECONDS / LLM_NUM_RETRIES; model to LLM_MODEL, then the panel default."""
    base_url = _selected_base_url()
    key_env = api_key_env_for_base(base_url)
    api_key = (os.environ.get(key_env, "") if key_env else "") or "none"
    chosen = model or os.environ.get("LLM_MODEL") or default_model(0, base_url=base_url)
    return LMConfig(
        model=chosen,
        base_url=base_url,
        api_key=api_key,
        temperature=temperature,
        timeout=(
            float(os.environ.get("LLM_TIMEOUT_SECONDS", "300"))
            if timeout is None
            else timeout
        ),
        num_retries=(
            int(os.environ.get("LLM_NUM_RETRIES", "2"))
            if num_retries is None
            else num_retries
        ),
        max_tokens=max_tokens,
    )

def optimizer_lm_config(role: str, model: str | None = None) -> LMConfig:
    """LM config for judge, reflection, or curator."""
    try:
        model_env, index, temperature, max_tokens = _OPTIMIZER_ROLES[role]
    except KeyError:
        raise ValueError(
            f"unknown optimizer LM role: {role!r} (expected one of {sorted(_OPTIMIZER_ROLES)})"
        ) from None
    if callable(max_tokens):
        max_tokens = max_tokens()
    chosen = model or os.environ.get(model_env) or default_model(index)
    timeout = None
    if max_tokens:
        timeout = float(os.environ.get("OPTIMIZER_TIMEOUT_SECONDS", "1800"))
    return role_lm_config(
        chosen, temperature=temperature, max_tokens=max_tokens, timeout=timeout
    )

@dataclass(frozen=True)
class GeneratorConfig:
    """Bounds for the corpus fan-out generation role."""

    model: str | None
    temperature: float
    max_tokens: int
    timeout: float
    num_retries: int

def generator_explore() -> bool:
    return os.environ.get("GENERATOR_EXPLORE", "1").strip().lower() not in (
        "0", "false", "no", ""
    )

def generator_target_cards() -> int:
    return int(os.environ.get("GENERATOR_TARGET_CARDS", "12"))

def generator_config() -> GeneratorConfig:
    return GeneratorConfig(
        model=os.environ.get("GENERATOR_MODEL"),
        temperature=0.0,
        max_tokens=int(os.environ.get("GENERATOR_MAX_TOKENS", "16384")),
        timeout=float(
            os.environ.get(
                "GENERATOR_TIMEOUT_SECONDS",
                os.environ.get("LLM_TIMEOUT_SECONDS", "180"),
            )
        ),
        num_retries=int(os.environ.get("GENERATOR_NUM_RETRIES", "0")),
    )

def generator_max_items() -> int:
    """Per-run corpus item budget when no explicit limit is given."""
    return int(os.environ.get("GENERATOR_MAX_ITEMS", "50"))

@dataclass(frozen=True)
class JudgeConfig:
    """Seed rater_config for an LLM judge queue row."""

    model: str
    base_url: str
    api_key_env: str
    temperature: float
    timeout_seconds: int
    num_retries: int

    def as_dict(self) -> dict:
        return asdict(self)

def judge_config(model: str | None = None) -> JudgeConfig:
    resolved = role_lm_config(
        model,
        temperature=0.0,
        timeout=180,
        num_retries=1,
    )
    provider_base_url = allowed_base_url(
        os.environ.get("LLM_PROVIDER_BASE_URL") or resolved.base_url
    )
    provider_model = os.environ.get("LLM_PROVIDER_MODEL") or resolved.model
    api_key_env = api_key_env_for_base(provider_base_url) or ""
    return JudgeConfig(
        model=provider_model,
        base_url=provider_base_url,
        api_key_env=api_key_env,
        temperature=0.0,
        timeout_seconds=180,
        num_retries=1,
    )

def optimizer_min_validation() -> int:
    return int(os.environ.get("OPTIMIZER_MIN_VALIDATION", "2"))

def optimizer_min_holdout() -> int:
    return int(os.environ.get("OPTIMIZER_MIN_HOLDOUT", "2"))

def optimizer_context_char_budget() -> int:
    return int(os.environ.get("OPTIMIZER_CONTEXT_CHAR_BUDGET", "48000"))
