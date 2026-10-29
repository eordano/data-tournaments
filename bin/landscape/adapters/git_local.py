"""git_local adapter: TIER1_SYSTEM evidence from a local checkout. Excerpts come from the
PINNED commit (``git show <commit>:<path>``), never the working tree. canonical_uri
``git:<remote-or-root>#<commit>[:<path>]``; https permalinks only for github.com remotes
via ``bin.workorder.normalize_remote_url``.
"""
from __future__ import annotations

from bin import gitutil
from bin.landscape.adapters._text import bounded_excerpt as _bounded_excerpt
from bin.landscape.adapters._text import now_iso as _now_iso
from bin.landscape.evidence import (
    MAX_EXCERPT_CHARS,
    BrowsableLink,
    EvidenceRef,
    SourceType,
    TrustTier,
)
from bin.workorder import RepoSnapshot, capture_repo_snapshot, normalize_remote_url

_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"

class GitLocalError(RuntimeError):
    """A git query needed for evidence failed."""

def _git(root: str, *args: str) -> str:
    """Raw stdout or GitLocalError; unlike ``bin.workorder._git`` a silent '' is not
    acceptable here."""
    try:
        return gitutil.git(root, *args, timeout=10, strip=False)
    except ValueError as exc:
        raise GitLocalError(str(exc)) from exc

def _uri_base(snap: RepoSnapshot) -> str:
    """Normalized remote when present (stable across checkouts), else the local root."""
    return normalize_remote_url(snap.remote) or snap.remote or snap.root

def _github_base(snap: RepoSnapshot) -> str:
    """Normalized https base iff the remote lives on github.com, else ''."""
    base = normalize_remote_url(snap.remote)
    return base if base.startswith("https://github.com/") else ""

def _snapshot(root: str) -> RepoSnapshot:
    snap = capture_repo_snapshot(root)
    if snap is None:
        raise GitLocalError(f"{root} is not inside a git repository")
    return snap

def _commit_link(gh: str, sha: str) -> BrowsableLink | None:
    if gh and sha:
        return BrowsableLink(label=f"Commit {sha[:12]}", url=f"{gh}/commit/{sha}", kind="commit")
    return None

def _ref(
    snap: RepoSnapshot,
    *,
    ref: str,
    revision: str,
    excerpt: str,
    link: BrowsableLink | None,
    why: str,
) -> EvidenceRef:
    return EvidenceRef(
        source_type=SourceType.GIT_REPO,
        canonical_uri=f"git:{_uri_base(snap)}#{ref}",
        revision=revision,
        retrieved_at=_now_iso(),
        trust_tier=TrustTier.TIER1_SYSTEM,
        excerpt=excerpt,
        browsable_link=link,
        why_selected=why,
    )

def repo_state_ref(root: str, *, why: str) -> EvidenceRef:
    """One TIER1_SYSTEM ref describing HEAD: commit, branch, remote, dirty."""
    snap = _snapshot(root)
    branch = _git(snap.root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    excerpt = (
        f"repo={snap.remote or snap.root} branch={branch} "
        f"commit={snap.base_commit} dirty={snap.dirty}"
    )
    return _ref(
        snap,
        ref=snap.base_commit,
        revision=snap.base_commit,
        excerpt=_bounded_excerpt(excerpt),
        link=_commit_link(_github_base(snap), snap.base_commit),
        why=why,
    )

def file_refs(
    root: str,
    paths: list[str],
    *,
    why: str,
    commit: str = "",
    max_chars: int = MAX_EXCERPT_CHARS,
) -> list[EvidenceRef]:
    """One ref per path, excerpt from ``git show <commit>:<path>``."""
    snap = _snapshot(root)
    commit = commit or snap.base_commit
    if not commit:
        raise GitLocalError(f"no commit to pin file content to in {root}")
    max_chars = min(max_chars, MAX_EXCERPT_CHARS)
    gh = _github_base(snap)
    refs: list[EvidenceRef] = []
    for path in paths:
        content = _git(snap.root, "show", f"{commit}:{path}")
        link = (
            BrowsableLink(label=f"Source: {path}", url=f"{gh}/blob/{commit}/{path}", kind="source")
            if gh
            else None
        )
        refs.append(
            _ref(
                snap,
                ref=f"{commit}:{path}",
                revision=commit,
                excerpt=_bounded_excerpt(content, max_chars),
                link=link,
                why=why,
            )
        )
    return refs

def recent_commit_refs(
    root: str, *, why: str, count: int = 10
) -> list[EvidenceRef]:
    """One ref per recent commit (bounded ``count``), newest first."""
    snap = _snapshot(root)
    count = max(1, min(int(count), 100))
    out = _git(
        snap.root,
        "log",
        f"--max-count={count}",
        f"--format=%H{_FIELD_SEP}%an{_FIELD_SEP}%aI{_FIELD_SEP}%s{_RECORD_SEP}",
    )
    gh = _github_base(snap)
    refs: list[EvidenceRef] = []
    for record in out.split(_RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        sha, author, date, subject = record.split(_FIELD_SEP, 3)
        refs.append(
            _ref(
                snap,
                ref=sha,
                revision=sha,
                excerpt=_bounded_excerpt(
                    f"commit {sha}\nauthor {author}\ndate {date}\n\n{subject}"
                ),
                link=_commit_link(gh, sha),
                why=why,
            )
        )
    return refs

def collect(
    config: dict, *, why: str, limits: dict | None = None
) -> list[EvidenceRef]:
    """config: ``root`` (required), ``paths`` (repo-relative, excerpted at the pin);
    limits: ``max_commits`` (10, 0 disables), ``max_chars`` (clamped to MAX_EXCERPT_CHARS)."""
    root = config.get("root", "")
    if not root:
        raise GitLocalError("git_local config requires 'root'")
    limits = limits or {}
    refs = [repo_state_ref(root, why=why)]
    paths = list(config.get("paths", []))
    if paths:
        refs.extend(
            file_refs(
                root,
                paths,
                why=why,
                max_chars=int(limits.get("max_chars", MAX_EXCERPT_CHARS)),
            )
        )
    max_commits = int(limits.get("max_commits", 10))
    if max_commits > 0:
        refs.extend(recent_commit_refs(root, why=why, count=max_commits))
    return refs
