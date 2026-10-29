"""WorkOrder: a reviewable, judgeable markdown work order produced by generation.

The MODEL supplies judgment (``WorkOrderDraft`` has exactly those fields; extra keys are
ignored, so provenance cannot be overridden). The SYSTEM supplies provenance: domain,
creation date, generation model, repository base commits / dirty state, source_ref, and
the tournament ``standing`` (the only orderable field the implementation queue may
schedule on); ``finalize_work_order`` stamps these; links / requester / reviewers stay
empty unless a human or integration provides them. Markdown is RENDERED from the object
(``to_markdown``), never stored as the source of truth.
"""
from __future__ import annotations

import posixpath
import re
from pathlib import Path

import pydantic

from bin import gitutil

SCHEMA_VERSION = 1

WORK_TYPES = ("bug-fix", "feature", "change-request", "refactor", "investigation")
PRIORITIES = ("P0", "P1", "P2", "P3")

MAX_WORKORDER_FILE_RULES = 512
_GLOB_CHARS = frozenset("*?")


def canonical_workorder_files(value: object) -> list[str]:
    """Canonical, repository-relative write rules from ``WorkOrder.files``.

    Rules name a file, a directory ending in ``/``, or a slash-aware glob
    using only ``*``, ``?`` and whole-segment ``**``. Escaping and ambiguous
    spellings are refused instead of being broadened by normalization.
    """
    if not isinstance(value, list):
        raise ValueError("files must be a list of repository-relative write rules")
    if len(value) > MAX_WORKORDER_FILE_RULES:
        raise ValueError(
            f"files has {len(value)} rules, over the {MAX_WORKORDER_FILE_RULES} cap"
        )

    out: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError("every files rule must be a string")
        if not raw or raw != raw.strip():
            raise ValueError(f"files rule {raw!r} must be non-empty with no outer whitespace")
        if "\\" in raw:
            raise ValueError(f"files rule {raw!r} must use '/' separators")
        if any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError(f"files rule {raw!r} contains a control character")
        if raw.startswith("/"):
            raise ValueError(f"files rule {raw!r} must be repository-relative")

        directory = raw.endswith("/")
        body = raw[:-1] if directory else raw
        if body.startswith("./"):
            raise ValueError(
                f"files rule {raw!r} must already be canonical; remove the leading './'"
            )
        parts = body.split("/")
        if not body or any(part in ("", ".", "..") for part in parts):
            raise ValueError(
                f"files rule {raw!r} is not a canonical repository-relative path"
            )
        has_glob = any(char in body for char in _GLOB_CHARS)
        if "[" in body or "]" in body:
            raise ValueError(f"files rule {raw!r} uses unsupported bracket glob syntax")
        if any("**" in part and part != "**" for part in parts):
            raise ValueError(
                f"files rule {raw!r} may use '**' only as a whole path segment"
            )
        if directory and has_glob:
            raise ValueError(
                f"files rule {raw!r} mixes directory and glob syntax; "
                "remove the trailing '/' to make it a glob"
            )

        canonical = posixpath.normpath(body) + ("/" if directory else "")
        if canonical not in out:
            out.append(canonical)
    return out


def _glob_pattern(rule: str) -> re.Pattern[str]:
    """Compile the deliberately small, slash-aware WorkOrder glob language."""
    chunks = ["^"]
    parts = rule.split("/")
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            chunks.append(".*" if last else "(?:[^/]+/)*")
            continue
        for char in part:
            if char == "*":
                chunks.append("[^/]*")
            elif char == "?":
                chunks.append("[^/]")
            else:
                chunks.append(re.escape(char))
        if not last:
            chunks.append("/")
    chunks.append("$")
    return re.compile("".join(chunks))


def workorder_path_is_allowed(path: str, files: list[str]) -> bool:
    """Whether one canonical git path is covered by canonical ``files`` rules."""
    if not path or path.startswith("/") or "\\" in path:
        return False
    if posixpath.normpath(path) != path or ".." in path.split("/"):
        return False
    for rule in files:
        if rule.endswith("/"):
            if path.startswith(rule):
                return True
        elif any(char in rule for char in _GLOB_CHARS):
            if _glob_pattern(rule).fullmatch(path):
                return True
        elif path == rule:
            return True
    return False


def workorder_scope_violations(
    paths: list[str], files: object
) -> tuple[list[str], list[str]]:
    """Return ``(outside, canonical_rules)`` for the complete staged diff."""
    rules = canonical_workorder_files(files)
    outside = sorted(
        path for path in paths if not workorder_path_is_allowed(path, rules)
    )
    return outside, rules

class RepoSnapshot(pydantic.BaseModel):
    root: str
    remote: str = ""
    base_commit: str = ""
    dirty: bool = False

class WorkOrderLink(pydantic.BaseModel):
    """System-derived or human-supplied link; never model-invented."""

    label: str
    url: str
    kind: str = "other"

    @pydantic.field_validator("url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        v = v.strip()
        if not v.startswith("https://"):
            raise ValueError("only https:// links are allowed")
        return v

def normalize_remote_url(remote: str) -> str:
    """Browsable https URL ('' when impossible) from https://, ssh://git@, git@host:org/repo, or bare host:org/repo forms."""
    r = (remote or "").strip()
    if not r:
        return ""
    r = r.removesuffix(".git")
    if r.startswith("https://"):
        return r
    if r.startswith("http://"):
        return "https://" + r[len("http://"):]
    if r.startswith("ssh://"):
        rest = r[len("ssh://"):]
        if "@" in rest.split("/", 1)[0]:
            rest = rest.split("@", 1)[1]
        return "https://" + rest
    r = r.removeprefix("git@")
    head, sep, tail = r.partition(":")
    if sep and "/" not in head and tail and not tail[0].isdigit():
        return f"https://{head}/{tail}"
    if "/" in r and "." in r.split("/", 1)[0]:
        return "https://" + r
    return ""

def derive_links(
    repos: list[RepoSnapshot], source_ref: str = ""
) -> list[WorkOrderLink]:
    """Repository homepage for any browsable remote; commit and source-file permalinks only for github.com remotes."""
    links: list[WorkOrderLink] = []
    for repo in repos:
        base = normalize_remote_url(repo.remote)
        if not base:
            continue
        links.append(WorkOrderLink(label="Repository", url=base, kind="repository"))
        is_github = base.startswith("https://github.com/")
        if repo.base_commit and is_github:
            links.append(
                WorkOrderLink(
                    label=f"Base commit {repo.base_commit[:12]}",
                    url=f"{base}/commit/{repo.base_commit}",
                    kind="commit",
                )
            )
            if source_ref and repo.root:
                try:
                    rel = Path(source_ref).resolve().relative_to(
                        Path(repo.root).resolve()
                    )
                    links.append(
                        WorkOrderLink(
                            label=f"Source: {rel.name}",
                            url=f"{base}/blob/{repo.base_commit}/{rel.as_posix()}",
                            kind="source",
                        )
                    )
                except ValueError:
                    pass
        break
    return links

def _git(root: str, *args: str) -> str:
    """'' on any failure: a snapshot never raises for a missing or broken repo."""
    try:
        return gitutil.git(root, *args, timeout=10)
    except ValueError:
        return ""

def capture_repo_snapshot(path: str) -> RepoSnapshot | None:
    """Git snapshot of the repo containing ``path`` (None when not a repo); captured once per run so every WorkOrder pins the same base commit."""
    toplevel = _git(str(path), "rev-parse", "--show-toplevel")
    if not toplevel:
        return None
    return RepoSnapshot(
        root=toplevel,
        remote=_git(toplevel, "remote", "get-url", "origin"),
        base_commit=_git(toplevel, "rev-parse", "HEAD"),
        dirty=bool(_git(toplevel, "status", "--porcelain")),
    )

class TournamentStanding(pydantic.BaseModel):
    """System-only position from pairwise comparison (win 3, draw 1, loss 0; a discarded item carries no standing). ``pair_keys`` are the sha256 pair identities the item was judged under: the no-rematch key and the join key for beat outcomes."""

    points: int = 0
    played: int = 0
    rank: int = 0
    rounds: int = 0
    pool_id: str = ""
    pair_keys: list[str] = []

    @pydantic.field_validator("points", "played", "rank", "rounds")
    @classmethod
    def _non_negative(cls, v: int, info) -> int:
        if v < 0:
            raise ValueError(f"{info.field_name} cannot be negative")
        return v

    @pydantic.model_validator(mode="after")
    def _consistent(self) -> TournamentStanding:
        if self.points > 3 * self.played:
            raise ValueError(
                f"points={self.points} exceeds the maximum 3 per match for "
                f"played={self.played} (a win is 3, a draw 1, a loss 0)"
            )
        if len(self.pair_keys) > self.played:
            raise ValueError(
                f"{len(self.pair_keys)} pair keys for played={self.played}; "
                "a match has at most one pair key and a bye has none"
            )
        if len(set(self.pair_keys)) != len(self.pair_keys):
            raise ValueError(
                "duplicate pair key: two items meet at most once, so a "
                "repeated pair key means a rematch was scored"
            )
        if self.rank and not self.played:
            raise ValueError(
                "a rank without a played match is a position nothing "
                "established; leave rank 0 until the item has been compared"
            )
        return self

class WorkOrderDraft(pydantic.BaseModel):
    """Model-supplied portion; no provenance fields, and unknown keys are ignored."""

    title: str
    goal: str
    plan: str
    work_type: str = "change-request"
    priority: str = "P2"
    priority_rationale: str = ""
    evidence: str = ""
    files: list[str] = pydantic.Field(default_factory=list, description=(
        "Enforced repository-relative write rules covering production changes and "
        "planned regression tests, including required test metadata. Ground exact "
        "paths or narrow directory/glob rules in repository evidence; these are "
        "not approximate navigation hints."
    ))
    acceptance_criteria: list[str] = []
    risks: list[str] = []

    @pydantic.field_validator("title")
    @classmethod
    def _bound_title(cls, v: str) -> str:
        return v.strip()[:120]

    @pydantic.field_validator("work_type")
    @classmethod
    def _known_work_type(cls, v: str) -> str:
        v = v.strip().lower()
        return v if v in WORK_TYPES else "change-request"

    @pydantic.field_validator("priority")
    @classmethod
    def _known_priority(cls, v: str) -> str:
        v = v.strip().upper()
        return v if v in PRIORITIES else "P2"

    @pydantic.field_validator("files")
    @classmethod
    def _canonical_write_scope(cls, v: list[str]) -> list[str]:
        return canonical_workorder_files(v)

class WorkOrder(WorkOrderDraft):
    """Finalized work order: model judgment + system provenance."""

    schema_version: int = SCHEMA_VERSION
    domain: str = ""
    created_at: str = ""
    models: list[str] = []
    repos: list[RepoSnapshot] = []
    source_ref: str = ""
    links: list[WorkOrderLink] = []
    requester: str = ""
    reviewers: list[str] = []
    standing: TournamentStanding | None = None

def finalize_work_order(
    draft: WorkOrderDraft,
    *,
    domain: str,
    created_at: str,
    models: list[str],
    repos: list[RepoSnapshot],
    source_ref: str = "",
    extra_links: list[WorkOrderLink] | None = None,
    standing: TournamentStanding | None = None,
) -> WorkOrder:
    """Provenance comes only from keyword arguments; links derive from captured git state plus ``extra_links``; ``standing`` is None when the item has not been through a tournament."""
    return WorkOrder(
        **draft.model_dump(),
        domain=domain,
        created_at=created_at,
        models=list(models),
        repos=list(repos),
        source_ref=source_ref,
        links=derive_links(list(repos), source_ref) + list(extra_links or []),
        standing=standing,
    )

def to_markdown(wo: WorkOrder) -> str:
    """Deterministic body shown to a judge: no title heading (callers display it) and NO ABSOLUTE SCORE — neither ``standing`` nor ``priority`` render, since a judge who sees a score compares scores instead of items. Operator views read the object."""
    meta = [
        f"**Domain:** {wo.domain or '—'} · **Created:** {wo.created_at or '—'} · "
        f"**Type:** {wo.work_type}"
    ]
    if wo.links:
        meta.append(
            "**Links:** " + " · ".join(f"[{l.label}]({l.url})" for l in wo.links)
        )
    if wo.models:
        meta.append(f"**Models:** {', '.join(wo.models)}")
    for repo in wo.repos:
        commit = repo.base_commit[:12] if repo.base_commit else "unknown"
        dirty = " *(dirty working tree)*" if repo.dirty else ""
        meta.append(f"**Repo:** {repo.remote or repo.root} @ `{commit}`{dirty}")
    if wo.source_ref:
        meta.append(f"**Source:** `{wo.source_ref}`")
    if wo.files:
        meta.append("**Files (write scope):** " + ", ".join(f"`{f}`" for f in wo.files))
    if wo.requester:
        meta.append(f"**Requester:** {wo.requester}")
    if wo.reviewers:
        meta.append(f"**Reviewers:** {', '.join(wo.reviewers)}")

    sections = ["  \n".join(meta), f"## Goal\n\n{wo.goal.strip()}"]
    if wo.evidence.strip():
        sections.append(f"## Context and evidence\n\n{wo.evidence.strip()}")
    sections.append(f"## Implementation plan\n\n{wo.plan.strip()}")
    for heading, items in (("Acceptance criteria", wo.acceptance_criteria),
                           ("Risks and open questions", wo.risks)):
        if items:
            sections.append(f"## {heading}\n\n" + "\n".join(f"- {i}" for i in items))
    return "\n\n".join(sections) + "\n"


def to_lane_contract(
    wo: WorkOrder,
    *,
    lane_key: str = "",
    deterministic_gates: tuple[str, ...] = (),
    llm_gates: tuple[str, ...] = (),
    max_review_rounds: int = 3,
) -> str:
    """Executable contract for one campaign lane, addressed to the implementation agent: frozen write scope + repo pin, explicit RED leg, deterministic gates before reviewers, fixed coordinator return shape."""
    if max_review_rounds < 1:
        raise ValueError("max_review_rounds must be at least 1")
    deterministic = tuple(g.strip() for g in deterministic_gates if g.strip())
    llm = tuple(g.strip() for g in llm_gates if g.strip())
    lane = lane_key.strip() or "unassigned"
    pins = [
        f"- `{repo.remote or repo.root}` @ `{repo.base_commit or 'UNPINNED'}`"
        for repo in wo.repos
    ] or ["- `UNPINNED` — stop and ask the coordinator for the campaign pin"]
    scope = [f"- `{path}`" for path in wo.files] or [
        "- No files declared — investigate read-only, then request an explicit write scope"
    ]
    acceptance = [f"- {item}" for item in wo.acceptance_criteria] or [
        "- The reported failure has an executable RED reproduction and GREEN regression test"
    ]
    ordered = [
        f"{i}. [deterministic] `{gate}`"
        for i, gate in enumerate(deterministic, 1)
    ]
    ordered.extend(
        f"{i}. [llm] {gate}"
        for i, gate in enumerate(llm, len(ordered) + 1)
    )
    if not ordered:
        ordered = ["1. No gates configured — do not claim the lane is validated"]

    sections = [
        f"# FIX CONTRACT — {lane}: {wo.title}",
        "## Immutable pin\n\n" + "\n".join(pins),
        (
            "## Write scope\n\n"
            + "\n".join(scope)
            + "\n\nDo not write outside this list without coordinator approval."
        ),
        "## Goal\n\n" + wo.goal.strip(),
        "## Acceptance criteria\n\n" + "\n".join(acceptance),
        (
            "## Required sequence\n\n"
            "1. Read repository instructions and the reviewer protocol from the target "
            "repository at the pinned revision; never approximate either.\n"
            "2. Add or isolate an executable RED test and record the intended failure.\n"
            "3. Make the smallest in-scope fix, then make the RED test GREEN.\n"
            "4. Run every ordered gate after each commit; do not start an LLM gate while "
            "a required deterministic gate is failing.\n"
            "5. On review FAIL, repair in this same lane and submit the new revision to a "
            "fresh full review."
        ),
        "## Ordered gates\n\n" + "\n".join(ordered),
        (
            "## Bounded review loop\n\n"
            f"At most {max_review_rounds} full review round(s). Archive every verdict and "
            "its provenance. If the final round fails, return `EXHAUSTED` with residual "
            "blockers; do not silently continue."
        ),
        (
            "## Return contract (at most 8 lines)\n\n"
            "`STATUS: PASS | FAIL | EXHAUSTED`\n\n"
            "`LANE: <lane key>`\n\n"
            "`REVISION: <work-order revision>`\n\n"
            "`HEAD: <commit or content digest>`\n\n"
            "`RED: <observed>/<intended>`\n\n"
            "`GREEN: <passed>/<total>`\n\n"
            "`GATES: <ordered compact results>`\n\n"
            "`BLOCKERS: <none or concise list>`"
        ),
    ]
    return "\n\n".join(sections) + "\n"
