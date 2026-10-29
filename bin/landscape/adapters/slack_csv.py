"""slack_csv adapter: exported #bug-reporting CSV (header ``ts,date,replies,text``) ->
TIER3_EXTERNAL refs. ``text`` usually follows the bug template (TITLE / DESCRIPTION /
STR / SYSTEM / REPRODUCTION INDEX / REPORTER ...); free-form prose is excerpted as-is.
``redact_text`` (shared with sentry_csv / github_autoclosed) rewrites ``<@U…>`` to
``<@user>`` and token shapes (xox?-, sk-, ghp\\_, long hex, long base64) to
``[REDACTED]``. ``retrieved_at`` comes from ``date``, never the wall clock.
"""
from __future__ import annotations

import html
import re

from bin.landscape.adapters._text import bounded_excerpt, csv_rows, limit_bounds
from bin.landscape.evidence import (
    MAX_EXCERPT_CHARS,
    EvidenceRef,
    SourceType,
    TrustTier,
)


class SlackPayloadError(ValueError):
    """Malformed slack-bugs CSV row; raised, never skipped."""

_MENTION_RE = re.compile(r"<@[UW][A-Z0-9]{2,}>")
_TOKEN_RES = (
    re.compile(r"xox[a-z]-[A-Za-z0-9-]{4,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"\b[A-Za-z0-9+/=_-]{40,}\b"),
)

def redact_text(text: str) -> str:
    """Mentions -> ``<@user>``, token-like strings -> ``[REDACTED]``; applied after
    html-unescaping, before excerpting."""
    text = _MENTION_RE.sub("<@user>", text)
    for pat in _TOKEN_RES:
        text = pat.sub("[REDACTED]", text)
    return text

_TEMPLATE_FIELDS = (
    "TITLE",
    "DESCRIPTION",
    "STR",
    "STEPS TO REPRODUCE",
    "EXPECTED",
    "CURRENT",
    "SYSTEM",
    "REPRODUCTION INDEX",
    "REPORTER",
)
_FIELD_RE = re.compile(
    r"(?im)^\s*[*_]{0,2}("
    + "|".join(re.escape(f) for f in _TEMPLATE_FIELDS)
    + r")[*_]{0,2}\s*:\s*"
)

def parse_template(text: str) -> dict[str, str]:
    """Template fields, or {} for free-form text."""
    parts = _FIELD_RE.split(text)
    if len(parts) < 3:
        return {}
    fields: dict[str, str] = {}
    for i in range(1, len(parts) - 1, 2):
        label = parts[i].upper()
        value = parts[i + 1].strip()
        if label and label not in fields:
            fields[label] = value
    return fields

def parse_report(
    row: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """One slack-bugs.csv row -> TIER3_EXTERNAL EvidenceRef."""
    if not isinstance(row, dict):
        raise SlackPayloadError("slack row must be a dict")
    ts = (row.get("ts") or "").strip()
    text = row.get("text")
    if not ts:
        raise SlackPayloadError("slack row missing required field 'ts'")
    if text is None or not str(text).strip():
        raise SlackPayloadError("slack row missing required field 'text'")

    clean = redact_text(html.unescape(str(text)))
    fields = parse_template(clean)
    date = (row.get("date") or "").strip()
    replies = str(row.get("replies") or "0").strip()

    lines = [f"slack #bug-reporting ts={ts} date={date} replies={replies}"]
    if fields:
        for label in _TEMPLATE_FIELDS:
            if fields.get(label):
                lines.append(f"{label}: {fields[label]}")
    else:
        lines.append(clean.strip())
    excerpt = "\n".join(lines)

    return EvidenceRef(
        source_type=SourceType.CHAT,
        canonical_uri=f"slack:{ts}",
        revision=ts,
        retrieved_at=date,
        trust_tier=TrustTier.TIER3_EXTERNAL,
        excerpt=bounded_excerpt(excerpt, max_chars),
        browsable_link=None,
        why_selected=why,
    )

def parse_reports(
    csv_text: str, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """Empty input -> []; malformed rows raise."""
    if not (csv_text or "").strip():
        return []
    max_items, max_chars = limit_bounds(limits)
    return [parse_report(r, why=why, max_chars=max_chars) for r in csv_rows(csv_text, max_items)]

def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``csv_text``."""
    csv_text = config.get("csv_text")
    if csv_text is None:
        raise SlackPayloadError("slack_csv config requires csv_text")
    return parse_reports(csv_text, why=why, limits=limits)
