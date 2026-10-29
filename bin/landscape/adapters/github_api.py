"""github_api adapter: already-fetched REST v3 JSON -> EvidenceRefs. Bodies are
user-authored, so every ref is TIER3_EXTERNAL; factual metadata sits only in the excerpt
header line. ``fetch`` (urllib, api.github.com) is exercised only by RUN_LIVE_TESTS-gated
tests.
"""
from __future__ import annotations

import json
import urllib.request

from bin.landscape.adapters._text import bounded_excerpt, limit_bounds, now_iso
from bin.landscape.evidence import (
    MAX_EXCERPT_CHARS,
    BrowsableLink,
    EvidenceRef,
    SourceType,
    TrustTier,
)

API_ROOT = "https://api.github.com"

class GitHubPayloadError(ValueError):
    """Payload is not the REST v3 shape; raised, never skipped."""

def _require(payload: dict, key: str, kind: str):
    """Fetch a required field or raise a clear GitHubPayloadError."""
    if not isinstance(payload, dict):
        raise GitHubPayloadError(f"{kind} payload must be a dict, got {type(payload).__name__}")
    if key not in payload or payload[key] is None:
        raise GitHubPayloadError(f"{kind} payload missing required field {key!r}")
    return payload[key]

def _browsable(url: str, label: str, kind: str) -> BrowsableLink | None:
    if isinstance(url, str) and url.startswith("https://"):
        return BrowsableLink(label=label, url=url, kind=kind)
    return None

def _ref(
    *,
    source_type: SourceType,
    canonical_uri: str,
    revision: str,
    header: str,
    body: str,
    link: BrowsableLink | None,
    why: str,
    max_chars: int,
) -> EvidenceRef:
    body = (body or "").strip()
    excerpt = header + ("\n\n" + body if body else "")
    return EvidenceRef(
        source_type=source_type,
        canonical_uri=canonical_uri,
        revision=revision,
        retrieved_at=now_iso(),
        trust_tier=TrustTier.TIER3_EXTERNAL,
        excerpt=bounded_excerpt(excerpt, max_chars),
        browsable_link=link,
        why_selected=why,
    )

def issue_ref(
    repo: str, payload: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """``repo`` is ``owner/name``; ``payload`` a REST v3 issue dict."""
    number, title, state, updated = (
        _require(payload, k, "issue") for k in ("number", "title", "state", "updated_at")
    )
    header = f"issue #{number} [{state}] {title} (updated {updated})"
    return _ref(
        source_type=SourceType.GITHUB_ISSUE,
        canonical_uri=f"https://github.com/{repo}/issues/{number}",
        revision=str(updated),
        header=header,
        body=payload.get("body") or "",
        link=_browsable(
            payload.get("html_url", ""), f"Issue #{number}", "issue"
        ),
        why=why,
        max_chars=max_chars,
    )

def pr_ref(
    repo: str, payload: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """``payload`` is a REST v3 pull-request dict (has head/base)."""
    number, title, state, updated, head, base = (
        _require(payload, k, "pull request")
        for k in ("number", "title", "state", "updated_at", "head", "base")
    )
    head_sha = _require(head, "sha", "pull request head")
    base_sha = _require(base, "sha", "pull request base")
    header = (
        f"pr #{number} [{state}] {title} "
        f"(head {head_sha[:12]} -> base {base_sha[:12]}, updated {updated})"
    )
    return _ref(
        source_type=SourceType.GITHUB_PR,
        canonical_uri=f"https://github.com/{repo}/pull/{number}",
        revision=str(head_sha),
        header=header,
        body=payload.get("body") or "",
        link=_browsable(payload.get("html_url", ""), f"PR #{number}", "pr"),
        why=why,
        max_chars=max_chars,
    )

def release_ref(
    repo: str, payload: dict, *, why: str, max_chars: int = MAX_EXCERPT_CHARS
) -> EvidenceRef:
    """``payload`` is a REST v3 release dict."""
    tag = _require(payload, "tag_name", "release")
    name = payload.get("name") or tag
    published = _require(payload, "published_at", "release")
    flags = (" [draft]" if payload.get("draft", False) else "") + (
        " [prerelease]" if payload.get("prerelease", False) else ""
    )
    header = f"release {tag} — {name}{flags} (published {published})"
    return _ref(
        source_type=SourceType.GITHUB_RELEASE,
        canonical_uri=f"https://github.com/{repo}/releases/tag/{tag}",
        revision=str(published),
        header=header,
        body=payload.get("body") or "",
        link=_browsable(payload.get("html_url", ""), f"Release {tag}", "other"),
        why=why,
        max_chars=max_chars,
    )

_PARSERS = {
    "issues": issue_ref,
    "pulls": pr_ref,
    "releases": release_ref,
}

def parse(
    repo: str,
    kind: str,
    payloads: list[dict],
    *,
    why: str,
    max_chars: int = MAX_EXCERPT_CHARS,
) -> list[EvidenceRef]:
    """``kind`` in issues | pulls | releases; malformed payloads raise."""
    try:
        parser = _PARSERS[kind]
    except KeyError:
        raise GitHubPayloadError(
            f"unknown github payload kind {kind!r}; known: "
            + ", ".join(sorted(_PARSERS))
        ) from None
    return [parser(repo, p, why=why, max_chars=max_chars) for p in payloads]

def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``repo`` ('owner/name'), ``issues``/``pulls``/``releases`` lists; limits:
    ``max_items`` per kind (30), ``max_chars``."""
    repo = config.get("repo", "")
    if not repo or "/" not in repo:
        raise GitHubPayloadError("github_api config requires repo='owner/name'")
    max_items, max_chars = limit_bounds(limits, 30)
    refs: list[EvidenceRef] = []
    for kind in ("issues", "pulls", "releases"):
        payloads = config.get(kind)
        if payloads:
            refs.extend(
                parse(repo, kind, list(payloads)[:max_items], why=why, max_chars=max_chars)
            )
    return refs

def fetch(config: dict, *, timeout: float = 20.0) -> dict:
    """LIVE fetch for ``config['repo']`` (RUN_LIVE_TESTS only); returns a ``collect``
    config."""
    repo = config.get("repo", "")
    if not repo or "/" not in repo:
        raise GitHubPayloadError("fetch config requires repo='owner/name'")
    per_page = int(config.get("per_page", 10))
    token = config.get("token", "")
    out: dict = {"repo": repo}
    for kind in config.get("kinds", ("issues", "pulls", "releases")):
        if kind not in _PARSERS:
            raise GitHubPayloadError(f"unknown fetch kind {kind!r}")
        url = f"{API_ROOT}/repos/{repo}/{kind}?per_page={per_page}&state=all"
        if kind == "releases":
            url = f"{API_ROOT}/repos/{repo}/releases?per_page={per_page}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "data-tournaments-landscape",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out[kind] = json.loads(resp.read().decode("utf-8"))
    return out
