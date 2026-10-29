"""github_autoclosed adapter: the campaign's autoclosed.csv (header
``issue,created,auto_closed,title,body``; stale-bot closed issues that may still
reproduce) -> TIER3_EXTERNAL refs, bodies html-unescaped, token-redacted and bounded.
``retrieved_at`` comes from ``auto_closed``, never the wall clock.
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


class GitHubAutoclosedPayloadError(ValueError):
    """Malformed autoclosed.csv row; raised, never skipped."""


def parse_row(
    repo: str, row: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """One row -> TIER3_EXTERNAL ref for ``github:<org/repo>#<issue>``."""
    if not isinstance(row, dict):
        raise GitHubAutoclosedPayloadError("autoclosed row must be a dict")
    number = require_field(row, "issue", GitHubAutoclosedPayloadError, "autoclosed row")
    title = require_field(row, "title", GitHubAutoclosedPayloadError, "autoclosed row")
    created = (row.get("created") or "").strip()
    auto_closed = (row.get("auto_closed") or "").strip()

    header = (
        f"issue #{number} auto-closed without fix: "
        f"{redact_text(html.unescape(title))}\n"
        f"created: {created or '?'}  auto_closed: {auto_closed or '?'}"
    )
    body = redact_text(html.unescape(row.get("body") or "")).strip()
    excerpt = header + ("\n\n" + body if body else "")

    return EvidenceRef(
        source_type=SourceType.GITHUB_ISSUE,
        canonical_uri=f"github:{repo}#{number}",
        revision=auto_closed,
        retrieved_at=auto_closed,
        trust_tier=TrustTier.TIER3_EXTERNAL,
        excerpt=bounded_excerpt(excerpt, max_chars),
        browsable_link=BrowsableLink(
            label=f"Issue #{number}",
            url=f"https://github.com/{repo}/issues/{number}",
            kind="issue",
        ),
        why_selected=why,
    )


def parse_rows(
    repo: str, csv_text: str, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """Empty input -> []; malformed rows raise."""
    if not (csv_text or "").strip():
        return []
    max_items, max_chars = limit_bounds(limits)
    return [
        parse_row(repo, r, why=why, max_chars=max_chars) for r in csv_rows(csv_text, max_items)
    ]


def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``repo`` ('org/name') + ``csv_text``."""
    repo = config.get("repo", "")
    if not repo or "/" not in repo:
        raise GitHubAutoclosedPayloadError(
            "github_autoclosed config requires repo='org/name'"
        )
    csv_text = config.get("csv_text")
    if csv_text is None:
        raise GitHubAutoclosedPayloadError(
            "github_autoclosed config requires csv_text"
        )
    return parse_rows(repo, csv_text, why=why, limits=limits)
