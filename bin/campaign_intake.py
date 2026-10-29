"""Campaign intake: signal adapters -> dedup gate -> findings.

Adapters assign tiers; TIER3 bodies never reach an LM. Dedup evidence (TIER1 lists) is
linked to each finding it suppresses. Slugs derive from the signal's canonical URI, so
re-ingesting is idempotent (existing slugs skipped).
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import campaigns, catalog
from bin.landscape.adapters import get_adapter

SIGNAL_KINDS = {
    "sentry-csv": "sentry_csv",
    "slack-csv": "slack_csv",
    "github-autoclosed": "github_autoclosed",
    "foundry-stories": "foundry_stories",
}

class IntakeError(RuntimeError):
    pass

def _uri_digest(uri: str) -> str:
    return hashlib.sha256(uri.encode("utf-8")).hexdigest()[:8]


def _slug_for(uri: str, title_hint: str = "") -> str:
    """8-hex URI-derived suffix is the identity; the title stem may drift, so dedup keys on
    the suffix."""
    words = re.findall(r"[a-z0-9]+", title_hint.lower())[:5]
    stem = "-".join(words) if words else "signal"
    return f"{stem}-{_uri_digest(uri)}"

def _title_from_excerpt(excerpt: str) -> str:
    first = (excerpt or "").strip().splitlines()[0] if excerpt else ""
    return first[:180] or "untitled signal"

_DEDUP_KINDS = {
    "open_prs_tsv": "open_prs",
    "inflight_tsv": "inflight",
    "prior_slugs_text": "prior_slugs",
}

_MIN_PLAIN_TOKEN_LEN = 6

def _keep_token(tok: str) -> bool:
    return len(tok) >= _MIN_PLAIN_TOKEN_LEN or bool(re.search(r"[-_0-9]", tok))

def _identifier_tokens(kind: str, content: str):
    """Identifier tokens from one dedup list: prior_slugs lines whole; TSV cells only when
    pure digits or '/', '-', '_' shapes ('feature/ban-dialog-copy' -> 'ban-dialog-copy');
    free-text cells never (title words must not suppress findings)."""
    for line in (content or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if kind == "prior_slugs":
            yield line.lower()
            continue
        for cell in line.split("\t"):
            cell = cell.strip().lower()
            if not cell or re.search(r"\s", cell):
                continue
            if re.fullmatch(r"\d+", cell):
                yield cell
            elif re.fullmatch(r"[a-z0-9][a-z0-9/_.-]*", cell) and re.search(
                r"[/_-]", cell
            ):
                yield cell.rsplit("/", 1)[-1]

def _tokens_for(dedup_cfg: dict) -> dict[str, str]:
    tokens: dict[str, str] = {}
    for key, kind in _DEDUP_KINDS.items():
        for tok in _identifier_tokens(kind, str(dedup_cfg.get(key, ""))):
            if _keep_token(tok):
                tokens.setdefault(tok, kind)
    return tokens

def _dedup_tokens(campaign_name: str, config: dict) -> tuple[dict[str, str], list]:
    """({token: source list}, dedup EvidenceRefs); tokens from structured fields only, the
    refs freeze the full lists."""
    dedup_cfg = {k: config[k] for k in _DEDUP_KINDS if config.get(k)}
    if not dedup_cfg:
        return {}, []
    refs = get_adapter("dedup_lists").collect(
        dedup_cfg, why=f"dedup gate for campaign {campaign_name}"
    )
    return _tokens_for(dedup_cfg), list(refs)

def _ensure_source(project: str, name: str, **fields: Any) -> dict:
    try:
        return catalog.get_source(project, name)
    except LookupError:
        catalog.create_source(project=project, name=name, **fields)
        return catalog.get_source(project, name)

def ingest(
    campaign_name: str,
    *,
    signals: dict[str, dict],
    dedup: dict | None = None,
    limits: dict | None = None,
    max_new: int | None = None,
) -> dict[str, Any]:
    """Run intake for a campaign.

    signals: {source_name: {kind: sentry-csv|slack-csv|github-autoclosed|foundry-stories,
    config}}; dedup: optional {open_prs_tsv, inflight_tsv, prior_slugs_text}; max_new:
    finding budget (evidence past it is still frozen, truncated=true).
    Returns {created, deduped: [{slug, reason}], skipped_existing, evidence_count,
    per_source: {name: count}, truncated}.
    """
    camp = campaigns.get_campaign(campaign_name)
    project_id = camp["project_id"]
    projects = {p["id"]: p["name"] for p in catalog.list_projects()}
    project_name = projects.get(project_id)
    if project_name is None:
        raise IntakeError(f"campaign {campaign_name!r} has no active project")

    tokens, dedup_refs = _dedup_tokens(campaign_name, dedup or {})

    existing = {f["slug"] for f in campaigns.list_findings(campaign_name)}
    existing_ids = {s.rsplit("-", 1)[-1] for s in existing}
    created: list[str] = []
    deduped: list[dict] = []
    skipped: list[str] = []
    per_source: dict[str, int] = {}
    evidence_count = 0
    truncated = False

    for source_name, spec in signals.items():
        kind = spec.get("kind", "")
        adapter_kind = SIGNAL_KINDS.get(kind)
        if adapter_kind is None:
            raise IntakeError(
                f"source {source_name!r}: unknown signal kind {kind!r}; "
                f"known: {', '.join(sorted(SIGNAL_KINDS))}"
            )
        src = _ensure_source(
            project_name, source_name, kind=kind,
            locator=spec.get("config", {}).get("locator", kind), trust_tier=3,
        )

        refs = get_adapter(adapter_kind).collect(
            spec.get("config", {}),
            why=f"campaign {campaign_name} intake from {source_name}",
            limits=limits,
        )
        per_source[source_name] = len(refs)

        for ref in refs:
            digest = catalog.insert_evidence_ref(ref, source_id=src["id"])
            evidence_count += 1
            if max_new is not None and len(created) >= max_new:
                truncated = True
                continue
            title = _title_from_excerpt(ref.excerpt)
            slug = _slug_for(ref.canonical_uri, title)
            if slug in existing or _uri_digest(ref.canonical_uri) in existing_ids:
                skipped.append(slug)
                continue
            hit = next(
                (
                    (tok, which)
                    for tok, which in tokens.items()
                    if tok and (tok in slug or tok in title.lower())
                ),
                None,
            )
            if hit is not None:
                deduped.append(
                    {"slug": slug, "reason": f"matched {hit[1]} entry {hit[0]!r}"}
                )
                continue
            campaigns.create_finding(
                campaign=campaign_name,
                slug=slug,
                title=title,
                source_kind=kind,
                dedup_notes="passed dedup gate"
                + (f" ({len(tokens)} tokens checked)" if tokens else " (no lists)"),
            )
            campaigns.link_finding_evidence(
                campaign=campaign_name,
                slug=slug,
                evidence_digest=digest,
                role="signal",
            )
            for dref in dedup_refs:
                campaigns.link_finding_evidence(
                    campaign=campaign_name,
                    slug=slug,
                    evidence_digest=catalog.insert_evidence_ref(
                        dref, source_id=src["id"]
                    ),
                    role="dedup",
                )
            existing.add(slug)
            existing_ids.add(_uri_digest(ref.canonical_uri))
            created.append(slug)

    return {
        "created": created,
        "deduped": deduped,
        "skipped_existing": skipped,
        "evidence_count": evidence_count,
        "per_source": per_source,
        "truncated": truncated,
    }


def ingest_from_spec(
    campaign_name: str,
    *,
    dedup: dict | None = None,
    limits: dict | None = None,
) -> dict[str, Any]:
    """Intake from the SweepSpec: each ``corpus`` entry is a source, ``intake.max_candidates``
    the budget; IntakeError without a spec or for an unserved adapter."""
    spec = campaigns.get_sweep_spec(campaign_name)
    if spec is None:
        raise IntakeError(
            f"campaign {campaign_name!r} has no sweep spec; use ingest() "
            "with explicit signals"
        )
    if not spec.corpus:
        raise IntakeError(f"sweep spec for {campaign_name!r} declares no corpus")
    kind_by_adapter = {v: k for k, v in SIGNAL_KINDS.items()}
    signals: dict[str, dict] = {}
    for i, src in enumerate(spec.corpus):
        kind = kind_by_adapter.get(src.adapter)
        if kind is None:
            raise IntakeError(
                f"corpus[{i}]: adapter {src.adapter!r} is not an intake "
                f"signal adapter; known: {', '.join(sorted(SIGNAL_KINDS.values()))}"
            )
        signals[f"{src.adapter}-{i}"] = {"kind": kind, "config": dict(src.config)}
    return ingest(
        campaign_name,
        signals=signals,
        dedup=dedup,
        limits=limits,
        max_new=spec.intake.max_candidates,
    )
