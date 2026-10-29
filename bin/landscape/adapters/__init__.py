"""Evidence-source adapters: modules exposing
``collect(config, *, why, limits=None) -> list[EvidenceRef]``. Trust tiers are
assigned here by system code, never by callers."""
from __future__ import annotations

from types import ModuleType

from bin.landscape.adapters import (
    bugsweep_corpus,
    dedup_lists,
    foundry_stories,
    git_local,
    github_api,
    github_autoclosed,
    sentry_csv,
    slack_csv,
    unity_cloud,
)
from bin.landscape.adapters.build_snapshot import assemble_snapshot

_REGISTRY: dict[str, ModuleType] = {
    "bugsweep_corpus": bugsweep_corpus,
    "dedup_lists": dedup_lists,
    "foundry_stories": foundry_stories,
    "git_local": git_local,
    "github_api": github_api,
    "github_autoclosed": github_autoclosed,
    "sentry_csv": sentry_csv,
    "slack_csv": slack_csv,
    "unity_cloud": unity_cloud,
}


def adapter_kinds() -> tuple[str, ...]:
    """Registered adapter kinds, sorted for stable display."""
    return tuple(sorted(_REGISTRY))


def get_adapter(kind: str) -> ModuleType:
    """KeyError listing the known kinds on a typo; no default fallback."""
    if kind == "git-local":
        kind = "git_local"
    try:
        return _REGISTRY[kind]
    except KeyError:
        raise KeyError(
            f"unknown adapter kind {kind!r}; known kinds: "
            + ", ".join(adapter_kinds())
        ) from None


__all__ = [
    "adapter_kinds",
    "assemble_snapshot",
    "bugsweep_corpus",
    "dedup_lists",
    "get_adapter",
    "git_local",
    "github_api",
    "github_autoclosed",
    "sentry_csv",
    "slack_csv",
]
