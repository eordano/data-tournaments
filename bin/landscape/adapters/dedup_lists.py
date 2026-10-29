"""dedup_lists adapter: one TIER1_SYSTEM EvidenceRef per provided list
(``open-prs.tsv`` number\\tbranch\\ttitle, ``inflight.tsv``,
``prior-campaign-slugs.txt`` one slug per line), uri
``dedup:<kind>@<sha256[:12] of content>``. ``retrieved_at`` defaults to "" (or the
config value); never the wall clock.
"""
from __future__ import annotations

import hashlib

from bin.landscape.adapters._text import bounded_excerpt, limit_bounds
from bin.landscape.adapters.slack_csv import redact_text
from bin.landscape.evidence import (
    MAX_EXCERPT_CHARS,
    EvidenceRef,
    SourceType,
    TrustTier,
)


class DedupPayloadError(ValueError):
    """dedup_lists config is missing every known list."""

_KINDS = {
    "open_prs_tsv": (
        "open_prs",
        "dedup gate: candidates already covered by an open PR are OUT",
    ),
    "inflight_tsv": (
        "inflight",
        "dedup gate: candidates already on the team's in-flight sheet are OUT",
    ),
    "prior_slugs_text": (
        "prior_slugs",
        "dedup gate: prior campaign lanes are OUT",
    ),
}

def list_ref(
    kind: str,
    content: str,
    *,
    why: str,
    role: str,
    retrieved_at: str = "",
    max_entries: int = 10,
    max_chars: int = MAX_EXCERPT_CHARS,
) -> EvidenceRef:
    """One whole dedup list -> one TIER1_SYSTEM EvidenceRef."""
    content = content or ""
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    rows = [ln for ln in content.splitlines() if ln.strip()]
    shown = rows[: max(1, max_entries)]
    lines = [f"{kind}: {len(rows)} rows"]
    lines.extend(
        "  " + redact_text(ln.replace("\t", " | ")) for ln in shown
    )
    if len(rows) > len(shown):
        lines.append(f"  … and {len(rows) - len(shown)} more")
    return EvidenceRef(
        source_type=SourceType.API,
        canonical_uri=f"dedup:{kind}@{sha[:12]}",
        revision=sha[:12],
        retrieved_at=retrieved_at,
        trust_tier=TrustTier.TIER1_SYSTEM,
        excerpt=bounded_excerpt("\n".join(lines), max_chars),
        browsable_link=None,
        why_selected=f"{why} — {role}",
    )

def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: any of ``open_prs_tsv`` / ``inflight_tsv`` / ``prior_slugs_text`` (raw
    content, at least one) + optional ``retrieved_at``. An empty list is still one ref;
    only no list key at all is an error."""
    if not any(key in config for key in _KINDS):
        raise DedupPayloadError(
            "dedup_lists config requires at least one of: "
            + ", ".join(sorted(_KINDS))
        )
    max_entries, max_chars = limit_bounds(limits, 10)
    retrieved_at = str(config.get("retrieved_at", ""))
    refs: list[EvidenceRef] = []
    for key, (kind, role) in _KINDS.items():
        if key in config and config[key] is not None:
            refs.append(
                list_ref(
                    kind,
                    str(config[key]),
                    why=why,
                    role=role,
                    retrieved_at=retrieved_at,
                    max_entries=max_entries,
                    max_chars=max_chars,
                )
            )
    return refs
