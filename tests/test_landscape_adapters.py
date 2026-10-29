"""bin/landscape/adapters: registry, git_local, github_api, snapshot assembly. No network: github_api uses tests/fixtures/github/*.json, git_local throwaway repos; live fetching is gated behind RUN_LIVE_TESTS=1."""
import json
import os
import subprocess
from pathlib import Path

import pydantic
import pytest

from bin.landscape import SourceType, TrustTier
from bin.landscape.adapters import (
    assemble_snapshot,
    git_local,
    github_api,
)
from bin.landscape.adapters.github_api import GitHubPayloadError
from bin.workorder import RepoSnapshot
from tests.conftest import hermetic_git_env

FIXTURES = Path(__file__).parent / "fixtures" / "github"

def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())

def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        env=hermetic_git_env(root),
    ).stdout.strip()

def _commit_all(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", message)

def _make_repo(root: Path, *, remote: str = "") -> str:
    """Repo with one committed file; returns the HEAD sha."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    (root / "README.md").write_text("pinned content line 1\npinned line 2\n")
    _commit_all(root, "init")
    if remote:
        _git(root, "remote", "add", "origin", remote)
    return _git(root, "rev-parse", "HEAD")

def test_file_refs_pin_commit_content_not_dirty_tree(tmp_path):
    head = _make_repo(tmp_path)
    (tmp_path / "README.md").write_text("DIRTY TREE CONTENT — must not leak\n")
    [ref] = git_local.file_refs(tmp_path, ["README.md"], why="w")
    assert "pinned content line 1" in ref.excerpt
    assert "DIRTY" not in ref.excerpt
    assert ref.revision == head
    assert ref.canonical_uri.endswith(f"#{head}:README.md")
    assert ref.trust_tier is TrustTier.TIER1_SYSTEM

def test_file_refs_at_explicit_older_commit(tmp_path):
    first = _make_repo(tmp_path)
    (tmp_path / "README.md").write_text("second version\n")
    _commit_all(tmp_path, "second")
    [ref] = git_local.file_refs(tmp_path, ["README.md"], why="w", commit=first)
    assert "pinned content line 1" in ref.excerpt
    assert "second version" not in ref.excerpt
    assert ref.revision == first

def test_git_local_collect_end_to_end(tmp_path):
    _make_repo(tmp_path)
    refs = git_local.collect(
        {"root": str(tmp_path), "paths": ["README.md"]},
        why="collect run",
        limits={"max_commits": 5},
    )
    assert len(refs) == 3
    assert all(r.trust_tier is TrustTier.TIER1_SYSTEM for r in refs)
    assert all(r.why_selected == "collect run" for r in refs)

def test_github_collect_mixed_kinds_and_limits():
    config = {
        "repo": "acme/widgets",
        "issues": [_fixture("issue.json")] * 3,
        "pulls": [_fixture("pull.json")],
        "releases": [_fixture("release.json")],
    }
    refs = github_api.collect(config, why="w", limits={"max_items": 2})
    kinds = [r.source_type for r in refs]
    assert kinds.count(SourceType.GITHUB_ISSUE) == 2
    assert kinds.count(SourceType.GITHUB_PR) == 1
    assert kinds.count(SourceType.GITHUB_RELEASE) == 1
    assert all(r.trust_tier is TrustTier.TIER3_EXTERNAL for r in refs)

def test_assemble_snapshot_digest_deterministic_across_order(tmp_path):
    _make_repo(tmp_path)
    refs = git_local.collect(
        {"root": str(tmp_path), "paths": ["README.md"]}, why="w"
    )
    repo = RepoSnapshot(root=str(tmp_path), base_commit=refs[0].revision)
    snap_a = assemble_snapshot(
        "widgets", refs, [repo], created_at="2026-08-17T00:00:00+00:00"
    )
    snap_b = assemble_snapshot(
        "widgets",
        list(reversed(refs)) + [refs[0]],
        [repo],
        created_at="2026-08-17T00:00:00+00:00",
    )
    assert snap_a.digest == snap_b.digest
    assert snap_a == snap_b
    assert len(snap_a.evidence) == len(refs)

def test_assemble_snapshot_wraps_mutable_repo_snapshots():
    ref = github_api.issue_ref("acme/widgets", _fixture("issue.json"), why="w")
    snap = assemble_snapshot(
        "widgets",
        [ref],
        [RepoSnapshot(root="/r", remote="git@github.com:acme/widgets.git",
                      base_commit="c" * 40)],
        created_at="2026-08-17T00:00:00+00:00",
    )
    with pytest.raises(pydantic.ValidationError):
        snap.repos[0].root = "/mutated"
    assert snap.evidence[0].digest == ref.digest

live = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_TESTS") != "1",
    reason="set RUN_LIVE_TESTS=1 to enable",
)

@live
@pytest.mark.live
def test_live_fetch_rejects_bad_repo():
    with pytest.raises(GitHubPayloadError):
        github_api.fetch({"repo": "no-slash"})
