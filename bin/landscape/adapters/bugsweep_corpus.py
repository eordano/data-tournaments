"""Bugsweep-corpus adapter (corpus/bugsweeps-2026-08/ shape): INDEX.md ledger rows ->
``campaign://<campaign>/finding/<slug>``, REVIEW-RULES.md rules ->
``review-rule://<ruleset>/<n>``; all TIER2_INTERNAL. Reads only inside ``root`` (the
corpus holds absolute symlinks to a remote host); excerpts pass through
``redact_text``.
"""
from __future__ import annotations

import re
from pathlib import Path

from bin.landscape.adapters._text import bounded_excerpt, limit_bounds
from bin.landscape.adapters.slack_csv import redact_text
from bin.landscape.evidence import EvidenceRef, SourceType, TrustTier

MAX_EXCERPT_CHARS = 1600

class BugsweepCorpusError(ValueError):
    """Malformed corpus config/content, or an unsafe path."""

def _safe_read(root: Path, rel: str) -> str:
    """Read ``rel`` under ``root``; refuse paths/symlinks escaping root."""
    root = root.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise BugsweepCorpusError(
            f"{rel!r} resolves outside the corpus root — refusing"
        ) from None
    if not target.is_file():
        raise BugsweepCorpusError(f"{rel!r} is not a readable file in the corpus")
    return target.read_text(encoding="utf-8", errors="replace")

_ROW_RE = re.compile(r"^\|\s*([a-z0-9][a-z0-9-]*)\s*\|(.+)\|\s*$")

def _doc_ref(uri: str, excerpt: str, why: str, max_chars: int) -> EvidenceRef:
    return EvidenceRef(
        source_type=SourceType.DOC,
        canonical_uri=uri,
        trust_tier=TrustTier.TIER2_INTERNAL,
        excerpt=bounded_excerpt(redact_text(excerpt), max_chars),
        why_selected=why,
    )

def parse_campaign_index(
    text: str,
    *,
    campaign: str,
    why: str,
    max_chars: int = MAX_EXCERPT_CHARS,
    max_items: int = 50,
) -> list[EvidenceRef]:
    """One TIER2 ref per ledger row; header/divider rows skipped; an EMPTY result raises."""
    refs: list[EvidenceRef] = []
    for line in text.splitlines():
        m = _ROW_RE.match(line.strip())
        if not m or m.group(1) == "slug":
            continue
        slug, rest = m.group(1), m.group(2)
        cells = [c.strip() for c in rest.split("|")]
        refs.append(
            _doc_ref(
                f"campaign://{campaign}/finding/{slug}",
                f"finding {slug} — " + " · ".join(c for c in cells if c),
                why,
                max_chars,
            )
        )
        if len(refs) >= max_items:
            break
    if not refs:
        raise BugsweepCorpusError(
            f"no ledger rows found for campaign {campaign!r} — wrong file?"
        )
    return refs

_RULE_RE = re.compile(r"^###\s+(\d+)\.\s+(.+)$")

def parse_review_rules(
    text: str,
    *,
    ruleset: str,
    why: str,
    max_chars: int = MAX_EXCERPT_CHARS,
    max_items: int = 50,
) -> list[EvidenceRef]:
    """One TIER2 ref per ``### N. <rule>`` heading, body attached."""
    refs: list[EvidenceRef] = []
    current: list | None = None

    def flush() -> None:
        if current is None:
            return
        n, title, body = current
        refs.append(
            _doc_ref(
                f"review-rule://{ruleset}/{n}",
                "\n".join([title, *body]).strip(),
                why,
                max_chars,
            )
        )

    for line in text.splitlines():
        m = _RULE_RE.match(line.strip())
        if m:
            flush()
            if len(refs) >= max_items:
                current = None
                break
            current = [m.group(1), m.group(2).strip(), []]
        elif current is not None:
            current[2].append(line)
    flush()
    if not refs:
        raise BugsweepCorpusError(
            f"no '### N.' rule headings found for ruleset {ruleset!r}"
        )
    return refs[:max_items]

def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``root`` (required), ``campaigns`` {name: INDEX.md path}, ``rulesets``
    {name: REVIEW-RULES.md path}."""
    root_str = config.get("root", "")
    if not root_str:
        raise BugsweepCorpusError("bugsweep_corpus config requires 'root'")
    root = Path(root_str)
    if not root.is_dir():
        raise BugsweepCorpusError(f"corpus root {root_str!r} is not a directory")
    max_items, max_chars = limit_bounds(limits, 50, MAX_EXCERPT_CHARS)

    refs: list[EvidenceRef] = []
    for name, rel in (config.get("campaigns") or {}).items():
        refs.extend(
            parse_campaign_index(
                _safe_read(root, rel),
                campaign=name,
                why=why,
                max_chars=max_chars,
                max_items=max_items,
            )
        )
    for name, rel in (config.get("rulesets") or {}).items():
        refs.extend(
            parse_review_rules(
                _safe_read(root, rel),
                ruleset=name,
                why=why,
                max_chars=max_chars,
                max_items=max_items,
            )
        )
    return refs
