"""foundry_stories adapter: catalyrst
``packages/features/src/stories/<surface>/<slug>/story.md`` (YAML frontmatter:
hypothesis, metric, decision rule, experiment; then prose) -> one TIER2_INTERNAL
EvidenceRef whose excerpt digests the frontmatter plus opening prose.
``spec.stories.tsx`` is generated from the story and not read. ``revision`` is a hash of
the bytes and ``retrieved_at`` is empty, so unchanged trees re-collect byte-identically.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from bin.landscape.adapters._text import bounded_excerpt
from bin.landscape.evidence import EvidenceRef, SourceType, TrustTier


class FoundryStoryError(ValueError):
    """Malformed story.md; raised, never skipped."""


def _split_frontmatter(text: str, path: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        raise FoundryStoryError(f"{path}: no YAML frontmatter")
    parts = text.split("\n---", 2)
    if len(parts) < 2:
        raise FoundryStoryError(f"{path}: unterminated frontmatter")
    try:
        meta = yaml.safe_load(parts[0][3:]) or {}
    except yaml.YAMLError as e:
        raise FoundryStoryError(f"{path}: bad frontmatter YAML: {e}") from e
    if not isinstance(meta, dict):
        raise FoundryStoryError(f"{path}: frontmatter is not a mapping")
    body = parts[1] if len(parts) == 2 else "\n---".join(parts[1:])
    return meta, body.lstrip("-").lstrip()


def _story_summary(meta: dict, body: str) -> str:
    head = str(meta.get("id") or "untitled story")
    if meta.get("status"):
        head += f" [{meta['status']}]"
    lines = [head]
    if meta.get("owner"):
        lines.append(f"owner: {meta['owner']}")
    hyp = meta.get("hypothesis") or {}
    if isinstance(hyp, dict):
        if hyp.get("statement"):
            lines.append(f"hypothesis: {' '.join(str(hyp['statement']).split())}")
        if hyp.get("because"):
            lines.append(f"because: {' '.join(str(hyp['because']).split())}")
    metric = meta.get("metric") or {}
    if isinstance(metric, dict) and metric.get("primary"):
        guard = ", ".join(metric.get("guardrails") or [])
        lines.append(
            f"metric: {metric.get('primary')} = "
            f"{metric.get('numerator', '?')} / {metric.get('denominator', '?')}"
            + (f" (guardrails: {guard})" if guard else "")
        )
    decision = meta.get("decision") or {}
    if isinstance(decision, dict) and decision.get("rule"):
        lines.append(f"decision: {' '.join(str(decision['rule']).split())}")
    prose = body.strip()
    if prose:
        lines.append("")
        lines.append(prose)
    return "\n".join(lines)


def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``root`` (stories tree, required), ``surfaces`` (first-level dirs, default
    all); limits: ``max_stories`` (200), ``max_chars``."""
    root = Path(config.get("root", ""))
    if not config.get("root"):
        raise FoundryStoryError("foundry_stories config requires 'root'")
    if not root.is_dir():
        raise FoundryStoryError(f"stories root {root} is not a directory")
    surfaces = config.get("surfaces")
    if surfaces is not None and (
        isinstance(surfaces, str)
        or not all(isinstance(s, str) for s in surfaces)
    ):
        raise FoundryStoryError(
            f"'surfaces' must be a list of directory names, got {surfaces!r}"
        )
    limits = limits or {}
    max_stories = int(limits.get("max_stories", 200))
    max_chars = int(limits.get("max_chars", 2000))

    story_paths = sorted(root.glob("*/*/story.md"))
    if surfaces:
        available = {p.parent.parent.name for p in story_paths}
        unknown = sorted(set(surfaces) - available)
        if unknown:
            raise FoundryStoryError(
                f"surface(s) {', '.join(unknown)} match no story directory "
                f"under {root} (have: {', '.join(sorted(available))})"
            )
        wanted = set(surfaces)
        story_paths = [p for p in story_paths if p.parent.parent.name in wanted]
    refs: list[EvidenceRef] = []
    for path in story_paths[:max_stories]:
        text = path.read_text(encoding="utf-8")
        meta, body = _split_frontmatter(text, str(path))
        rel = path.relative_to(root)
        story_id = str(meta.get("id") or rel.parent)
        refs.append(
            EvidenceRef(
                source_type=SourceType.DOC,
                canonical_uri=f"story:{rel.parent}#{story_id}",
                revision=hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
                trust_tier=TrustTier.TIER2_INTERNAL,
                excerpt=bounded_excerpt(_story_summary(meta, body), max_chars),
                why_selected=why,
            )
        )
    return refs
