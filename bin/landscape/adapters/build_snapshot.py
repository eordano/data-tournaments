"""assemble_snapshot: EvidenceRefs + RepoSnapshots -> frozen LandscapeSnapshot (mutable
RepoSnapshots are re-wrapped as FrozenRepoSnapshot)."""
from __future__ import annotations

from collections.abc import Iterable

from bin.landscape.adapters._text import now_iso
from bin.landscape.evidence import EvidenceRef
from bin.landscape.snapshot import FrozenRepoSnapshot, LandscapeSnapshot
from bin.workorder import RepoSnapshot


def assemble_snapshot(
    project: str,
    collected: list[EvidenceRef],
    repos: Iterable[RepoSnapshot] = (),
    *,
    created_at: str | None = None,
) -> LandscapeSnapshot:
    """``created_at`` defaults to now; pass it explicitly for reproducible digests."""
    frozen_repos = tuple(
        repo
        if isinstance(repo, FrozenRepoSnapshot)
        else FrozenRepoSnapshot(**repo.model_dump())
        for repo in repos
    )
    return LandscapeSnapshot(
        project=project,
        created_at=now_iso() if created_at is None else created_at,
        evidence=tuple(collected),
        repos=frozen_repos,
    )
