"""Small shared helpers for evidence adapters (no contract logic here)."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

from bin.landscape.evidence import MAX_EXCERPT_CHARS

TRUNCATION_NOTE = "\n… [truncated]"


def now_iso() -> str:
    """ISO-8601 UTC timestamp for ``retrieved_at`` stamping."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def bounded_excerpt(text: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    """Truncate to ``limit`` with a visible note (EvidenceRef's validator would clip
    silently)."""
    limit = min(limit, MAX_EXCERPT_CHARS)
    if len(text) <= limit:
        return text
    return text[: limit - len(TRUNCATION_NOTE)] + TRUNCATION_NOTE


def limit_bounds(
    limits: dict | None, max_items: int = 50, max_chars: int = MAX_EXCERPT_CHARS
) -> tuple[int, int]:
    """(max_items >= 1, max_chars) from an adapter ``limits`` dict with defaults."""
    limits = limits or {}
    return (
        max(1, int(limits.get("max_items", max_items))),
        int(limits.get("max_chars", max_chars)),
    )


def csv_rows(csv_text: str, max_items: int) -> list[dict]:
    return list(csv.DictReader(io.StringIO(csv_text)))[:max_items]


def require_field(row: dict, key: str, error: type[ValueError], what: str) -> str:
    """Non-empty stripped ``row[key]`` or ``error(f"{what} missing required field ...")``."""
    value = (row.get(key) or "").strip()
    if not value:
        raise error(f"{what} missing required field {key!r}")
    return value
