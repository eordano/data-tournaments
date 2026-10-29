"""sentry_csv adapter: an exported Sentry weekly-issues CSV (header
short_id,week_events,user_count,level,substatus,lifetime_events,first_seen,last_seen,
title,culprit,permalink) -> TIER3_EXTERNAL refs. Missing short_id/title/permalink
raises SentryPayloadError. ``retrieved_at`` comes from ``last_seen``, never the wall
clock.
"""
from __future__ import annotations

import html

from bin.landscape.adapters._text import (
    bounded_excerpt,
    csv_rows,
    limit_bounds,
    require_field,
)
from bin.landscape.adapters.slack_csv import redact_text
from bin.landscape.evidence import (
    MAX_EXCERPT_CHARS,
    BrowsableLink,
    EvidenceRef,
    SourceType,
    TrustTier,
)


class SentryPayloadError(ValueError):
    """Malformed sentry-week CSV row; raised, never skipped."""


def parse_issue(
    row: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """One sentry-week.csv row -> TIER3_EXTERNAL EvidenceRef."""
    if not isinstance(row, dict):
        raise SentryPayloadError("sentry row must be a dict")
    short_id, title, permalink = (
        require_field(row, k, SentryPayloadError, "sentry row")
        for k in ("short_id", "title", "permalink")
    )

    clean = lambda s: redact_text(html.unescape(s))
    lines = [f"{short_id}: {clean(title)}"]
    culprit = (row.get("culprit") or "").strip()
    if culprit:
        lines.append(f"culprit: {clean(culprit)}")
    lines.append(
        "events: week={w} lifetime={l} users={u}".format(
            w=(row.get("week_events") or "?").strip(),
            l=(row.get("lifetime_events") or "?").strip(),
            u=(row.get("user_count") or "?").strip(),
        )
    )
    level = (row.get("level") or "").strip()
    substatus = (row.get("substatus") or "").strip()
    if level or substatus:
        lines.append(f"level={level or '?'} substatus={substatus or '?'}")
    excerpt = "\n".join(lines)

    browsable = None
    if permalink.startswith("https://"):
        browsable = BrowsableLink(
            label=f"Sentry {short_id}", url=permalink, kind="issue"
        )

    last_seen = (row.get("last_seen") or "").strip()
    return EvidenceRef(
        source_type=SourceType.API,
        canonical_uri=f"sentry:{short_id}",
        revision=last_seen,
        retrieved_at=last_seen,
        trust_tier=TrustTier.TIER3_EXTERNAL,
        excerpt=bounded_excerpt(excerpt, max_chars),
        browsable_link=browsable,
        why_selected=why,
    )


def parse_issues(
    csv_text: str, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """Empty input -> []; malformed rows raise."""
    if not (csv_text or "").strip():
        return []
    max_items, max_chars = limit_bounds(limits)
    return [parse_issue(r, why=why, max_chars=max_chars) for r in csv_rows(csv_text, max_items)]


def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``csv_text``."""
    csv_text = config.get("csv_text")
    if csv_text is None:
        raise SentryPayloadError("sentry_csv config requires csv_text")
    return parse_issues(csv_text, why=why, limits=limits)
