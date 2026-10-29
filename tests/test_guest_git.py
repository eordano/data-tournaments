import os
from pathlib import Path
import subprocess

import pytest

from bin import branch_author, guest_git


def git(root, *args, **kwargs):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True, text=True, **kwargs).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "old-only.txt").write_text("not present in the permitted snapshot\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "old history")
    old_blob = git(repo, "rev-parse", "HEAD:old-only.txt")
    git(repo, "rm", "old-only.txt")
    (repo / "tracked.txt").write_text("baseline\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "selected baseline")
    git(repo, "remote", "add", "origin", "https://private.example.invalid/repository")
    (repo / ".git/hooks/pre-commit").write_text("host hook must not be copied")
    worktree = tmp_path / "worktree"
    git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
    return repo, worktree, old_blob


def test_snapshot_supports_diff_without_host_git_history_or_configuration(checkout):
    repo, worktree, old_blob = checkout
    control = branch_author._capture_worktree_git(worktree, str(repo))
    original_gitfile = (worktree / ".git").read_bytes()
    head = git(worktree, "rev-parse", "HEAD")
    with guest_git.snapshot(control) as directory:
        env = {**os.environ, **guest_git.environment(directory, worktree)}
        assert git(worktree, "rev-parse", "HEAD", env=env) == head
        assert git(worktree, "log", "--format=%H", env=env) == head
        assert git(worktree, "status", "--porcelain", env=env) == ""
        assert git(worktree, "remote", "-v", env=env) == ""
        assert not list((directory / "hooks").glob("*"))
        assert not (directory / "objects/info/alternates").exists()
        missing = subprocess.run(["git", "cat-file", "-e", old_blob], cwd=worktree,
                                 env=env, capture_output=True)
        assert missing.returncode != 0
        hidden_git = repo / "hidden-host-git"
        (repo / ".git").rename(hidden_git)
        try:
            (worktree / "tracked.txt").write_text("candidate\n")
            assert git(worktree, "status", "--porcelain", env=env) == "M tracked.txt"
            patch = git(worktree, "diff", "HEAD", "--", "tracked.txt", env=env)
            assert "-baseline" in patch and "+candidate" in patch
            git(worktree, "diff", "--check", env=env)
        finally:
            hidden_git.rename(repo / ".git")
    assert not directory.exists()
    assert (worktree / ".git").read_bytes() == original_gitfile
    assert git(worktree, "rev-parse", "HEAD") == head


def test_snapshot_is_removed_on_guest_failure(checkout):
    repo, worktree, _ = checkout
    with pytest.raises(RuntimeError, match="guest failed"):
        with guest_git.snapshot(branch_author._capture_worktree_git(worktree, str(repo))) as directory:
            raise RuntimeError("guest failed")
    assert not directory.exists()


@pytest.mark.parametrize("create_root", [True, False])
def test_store_snapshot_requires_gc_root_and_cleans_it(monkeypatch, tmp_path, create_root):
    store = "/nix/store/" + "a" * 32 + "-baseline.git"
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if "--realise" in argv and create_root:
            Path(argv[argv.index("--add-root") + 1]).symlink_to(store)
        return subprocess.CompletedProcess(argv, 0, stdout=store + "\n")

    monkeypatch.setattr(guest_git.subprocess, "run", run)
    if create_root:
        with pytest.raises(RuntimeError, match="guest failure"):
            with guest_git.freeze(tmp_path / "baseline.git") as directory:
                assert str(directory) == store
                raise RuntimeError("guest failure")
    else:
        with pytest.raises(RuntimeError, match="GC root was not created"):
            with guest_git.freeze(tmp_path / "baseline.git"):
                pytest.fail("must not run without a root")
    assert "--add" in calls[0]
    assert "--realise" in calls[1]
    assert not Path(calls[1][calls[1].index("--add-root") + 1]).parent.exists()


def test_repair_snapshot_exposes_only_candidate_and_immediate_parent(checkout):
    repo, worktree, old_blob = checkout
    parent = git(worktree, 'rev-parse', 'HEAD')
    (worktree / 'tracked.txt').write_text('candidate\n')
    git(worktree, 'commit', '-am', 'candidate fix', '-q')
    head = git(worktree, 'rev-parse', 'HEAD')
    control = branch_author._capture_worktree_git(worktree, str(repo))
    with guest_git.snapshot(control, include_parent=True) as directory:
        env = {**os.environ, **guest_git.environment(directory, worktree)}
        assert git(worktree, 'log', '--format=%H', env=env).splitlines() == [head, parent]
        patch = git(worktree, 'diff', 'HEAD^', 'HEAD', '--', 'tracked.txt', env=env)
        assert '-baseline' in patch and '+candidate' in patch
        assert git(worktree, 'show', '--format=', '--name-only', 'HEAD', env=env) == 'tracked.txt'
        assert git(worktree, 'remote', '-v', env=env) == ''
        assert not (directory / 'objects/info/alternates').exists()
        missing = subprocess.run(['git', 'cat-file', '-e', old_blob], cwd=worktree, env=env, capture_output=True)
        assert missing.returncode != 0
