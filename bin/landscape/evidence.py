"""EvidenceRef: the frozen, content-addressed atom of a landscape (``digest``/``id``
derive from the content fields).

Trust tiers (drive role-shaping in bin.landscape.pack): TIER1_SYSTEM system-captured
facts; TIER2_INTERNAL team-authored; TIER3_EXTERNAL untrusted external text, never
reaches the executor role and never selects tools or approves anything.
"""
from __future__ import annotations

from enum import Enum
from typing import Any

import pydantic

from bin.landscape.canonical import content_digest
from bin.workorder import WorkOrderLink

MAX_EXCERPT_CHARS = 2000

class SourceType(str, Enum):
    GIT_REPO = "git_repo"
    GITHUB_ISSUE = "github_issue"
    GITHUB_PR = "github_pr"
    GITHUB_RELEASE = "github_release"
    CI_BUILD = "ci_build"
    DOC = "doc"
    CHAT = "chat"
    API = "api"
    MCP_RESOURCE = "mcp_resource"

class TrustTier(str, Enum):
    TIER1_SYSTEM = "tier1_system"
    TIER2_INTERNAL = "tier2_internal"
    TIER3_EXTERNAL = "tier3_external"

class BrowsableLink(WorkOrderLink):
    """Frozen WorkOrderLink (https-only)."""

    model_config = pydantic.ConfigDict(frozen=True)

class EvidenceRef(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True)

    source_type: SourceType
    canonical_uri: str
    revision: str = ""
    retrieved_at: str = ""
    trust_tier: TrustTier
    excerpt: str = ""
    browsable_link: BrowsableLink | None = None
    why_selected: str = ""

    @pydantic.field_validator("canonical_uri")
    @classmethod
    def _nonempty_uri(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("canonical_uri must be non-empty")
        return v

    @pydantic.field_validator("excerpt", "why_selected")
    @classmethod
    def _bound_text(cls, v: str) -> str:
        return v[:MAX_EXCERPT_CHARS]

    def _content_payload(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type.value,
            "canonical_uri": self.canonical_uri,
            "revision": self.revision,
            "retrieved_at": self.retrieved_at,
            "trust_tier": self.trust_tier.value,
            "excerpt": self.excerpt,
            "browsable_link": (
                self.browsable_link.model_dump() if self.browsable_link else None
            ),
            "why_selected": self.why_selected,
        }

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def digest(self) -> str:
        """Content digest — the identity of this evidence."""
        return content_digest(self._content_payload())

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def id(self) -> str:
        """Short content-derived citation id; the full digest disambiguates."""
        return "ev-" + self.digest[:16]
