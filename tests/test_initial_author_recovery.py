"""Crash-boundary contracts for initial branch authoring; real local Git/SQLite."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from tests.test_fix_branches import (
    _commit,
    _git,
    _make_fix_branch,
    _make_repo,
    _policy,
    _validate_current,
)

FIX = {
    "files": {"README.md": "durable fix\n"},
    "label": "durable-initial-author",
}


@pytest.fixture
def ba(tmp_data_home):
    from bin import branch_author

    branch_author.init()
    return branch_author


@pytest.fixture
def fb(tmp_data_home):
    from bin import fix_branches

    fix_branches.init()
    return fix_branches


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_repo(tmp_path)


@pytest.fixture
def raw(tmp_data_home):
    conn = sqlite3.connect(str(tmp_data_home / "judgements.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    yield conn
    conn.close()


def _author(ba, repo: Path, branch_name: str = "fix/durable") -> dict:
    return ba.author_branch(
        str(repo),
        base_ref="main",
        branch_name=branch_name,
        backend="fixture",
        backend_config=FIX,
        workorder_files=["README.md"],
        allow_unresolved=True,
        workorder_ref="durable-work-order",
        work_type="bug-fix",
        author_context={"WORKORDER_DISPATCH_ID": "41"},
    )


def _count(raw, table: str) -> int:
    return raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _anchor(ba, repo: Path, transition: dict) -> str:
    return _git(
        repo,
        "rev-parse",
        "--verify",
        ba._author_anchor_ref(transition["contract_digest"]),
    )


def test_commit_before_anchor_is_recovered_exactly(ba, repo, raw, monkeypatch):
    real_anchor = ba._anchor_prepared_author_commit

    def die_after_commit(*_args, **_kwargs):
        raise KeyboardInterrupt("crash after detached commit")

    monkeypatch.setattr(ba, "_anchor_prepared_author_commit", die_after_commit)
    with pytest.raises(KeyboardInterrupt, match="detached commit"):
        _author(ba, repo)

    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["candidate_head_sha"] is None
    worktree = ba._author_worktree_path(transition["contract_digest"])
    assert worktree.exists()
    candidate = ba._worktree_git(
        ba._capture_worktree_git(worktree, str(repo)), "rev-parse", "HEAD"
    )
    assert candidate != transition["base_sha"]
    assert not ba._branch_exists(str(repo), "fix/durable")
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0

    monkeypatch.setattr(ba, "_anchor_prepared_author_commit", real_anchor)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert result["head_sha"] == candidate
    assert not worktree.exists()
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1


def test_anchor_before_candidate_row_is_recovered_exactly(ba, repo, raw, monkeypatch):
    real_record = ba._record_author_candidate

    def die_after_anchor(*_args, **_kwargs):
        raise KeyboardInterrupt("crash after anchor")

    monkeypatch.setattr(ba, "_record_author_candidate", die_after_anchor)
    with pytest.raises(KeyboardInterrupt, match="after anchor"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["candidate_head_sha"] is None
    anchored = _anchor(ba, repo, transition)
    assert not ba._branch_exists(str(repo), "fix/durable")

    monkeypatch.setattr(ba, "_record_author_candidate", real_record)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert result["head_sha"] == anchored
    assert _count(raw, "branch_author_transition_candidate") == 1
    assert _count(raw, "branch_author_transition_event") == 1


def test_branch_registration_insert_rolls_back_and_recovers(
    ba, fb, repo, raw, monkeypatch
):
    real_insert = fb._insert_branch_locked

    def insert_then_die(*args, **kwargs):
        real_insert(*args, **kwargs)
        raise KeyboardInterrupt("crash after registration insert")

    monkeypatch.setattr(fb, "_insert_branch_locked", insert_then_die)
    with pytest.raises(KeyboardInterrupt, match="registration insert"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["candidate_head_sha"]
    assert _git(repo, "rev-parse", "fix/durable") == transition["candidate_head_sha"]
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0
    assert _count(raw, "branch_author_transition_event") == 0

    monkeypatch.setattr(fb, "_insert_branch_locked", real_insert)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert result["head_sha"] == transition["candidate_head_sha"]
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1


def test_authoring_insert_rolls_back_and_recovers(ba, repo, raw, monkeypatch):
    real_insert = ba._insert_initial_authoring_locked

    def insert_then_die(*args, **kwargs):
        real_insert(*args, **kwargs)
        raise KeyboardInterrupt("crash after authoring insert")

    monkeypatch.setattr(ba, "_insert_initial_authoring_locked", insert_then_die)
    with pytest.raises(KeyboardInterrupt, match="authoring insert"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["candidate_head_sha"]
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0
    assert _count(raw, "branch_author_transition_event") == 0

    monkeypatch.setattr(ba, "_insert_initial_authoring_locked", real_insert)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1


def test_db_commit_before_anchor_cleanup_is_idempotent(ba, repo, raw, monkeypatch):
    real_git = ba._git

    def die_on_anchor_delete(repo_path, *args):
        if (
            len(args) >= 3
            and args[0:2] == ("update-ref", "-d")
            and args[2].startswith("refs/data-tournaments/author-prepared/")
        ):
            raise KeyboardInterrupt("crash before anchor cleanup")
        return real_git(repo_path, *args)

    monkeypatch.setattr(ba, "_git", die_on_anchor_delete)
    with pytest.raises(KeyboardInterrupt, match="anchor cleanup"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["terminal_kind"] == "finalized"
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1
    ids = (transition["fix_branch_id"], transition["authoring_id"])

    monkeypatch.setattr(ba, "_git", real_git)
    result = _author(ba, repo)
    assert (result["fix_branch_id"], result["authoring_id"]) == ids
    assert result["recovered"] is True
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1


def test_noncooperating_ref_move_rolls_back_both_rows(ba, repo, raw, monkeypatch):
    _git(repo, "checkout", "-b", "attacker")
    attacker = _commit(repo, "attacker.txt", "foreign\n", "foreign candidate")
    _git(repo, "checkout", "main")
    real_insert = ba._insert_initial_authoring_locked

    def insert_then_move(conn, transition, attempt, fix_branch_id):
        authoring_id = real_insert(conn, transition, attempt, fix_branch_id)
        ba._git(
            transition["repo_path"],
            "update-ref",
            f"refs/heads/{transition['branch_name']}",
            attacker,
            transition["candidate_head_sha"],
        )
        return authoring_id

    monkeypatch.setattr(ba, "_insert_initial_authoring_locked", insert_then_move)
    with pytest.raises(ba.AuthoringError, match="target branch moved"):
        _author(ba, repo)
    assert _git(repo, "rev-parse", "fix/durable") == attacker
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0
    assert _count(raw, "branch_author_transition_event") == 0


def test_semantic_refusal_is_terminal_and_backend_is_not_reentered(
    ba, repo, raw, monkeypatch
):
    class Refuter:
        name = "command"
        calls = 0

        def provenance(self):
            return {"backend": "command", "config_digest": "f" * 64}

        def apply(self, *_args, **_kwargs):
            self.calls += 1
            raise ba.WorkOrderRefused("the named subsystem is absent")

    refuter = Refuter()
    monkeypatch.setattr(ba, "_make_backend", lambda *_args: refuter)
    with pytest.raises(ba.WorkOrderRefused) as first:
        _author(ba, repo)
    with pytest.raises(ba.WorkOrderRefused) as second:
        _author(ba, repo)
    assert refuter.calls == 1
    assert first.value.refusal_id == second.value.refusal_id
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["terminal_kind"] == "refused"
    assert _count(raw, "work_type_refusal") == 1
    assert _count(raw, "branch_author_transition_event") == 1
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0


def test_expected_head_registration_rechecks_live_ref(fb, repo, raw, monkeypatch):
    expected = _make_fix_branch(repo)
    _git(repo, "checkout", "fix/widget")
    moved = _commit(repo, "later.txt", "later\n", "move during registration")
    _git(repo, "checkout", "main")
    with pytest.raises(ValueError, match="moved before registration"):
        fb.register_branch(str(repo), "fix/widget", expected_head_sha=expected)
    assert _git(repo, "rev-parse", "fix/widget") == moved
    assert _count(raw, "fix_branch") == 0


def test_exact_branch_policy_authorizes_head_bound_event(
    fb, repo, raw, tmp_data_home, monkeypatch
):
    from bin import catalog

    monkeypatch.setenv("DT_OPERATOR", "alice")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "test-session")
    _make_fix_branch(repo)
    branch_id = fb.register_branch(str(repo), "fix/widget")
    _validate_current(fb, branch_id)
    _policy(catalog, scope="branchfix:fix/widget", approvers=("alice",))
    review = fb.record_review(branch_id, reviewer="alice", decision="approve")
    event = raw.execute(
        "SELECT temporal_workflow_id, identity_source FROM approval_event WHERE id=?",
        (review["approval_event_id"],),
    ).fetchone()
    assert event["temporal_workflow_id"] == (
        f"branchfix:fix/widget:{fb.get_branch(branch_id)['head_sha'][:12]}"
    )
    assert event["identity_source"] == "test-session"


@pytest.mark.parametrize(
    "callback",
    [
        lambda conn, _validation_id: conn.commit(),
        lambda conn, _validation_id: conn.execute("/* no escape */ COMMIT"),
    ],
)
def test_validation_callback_cannot_end_owned_transaction(fb, repo, raw, callback):
    _make_fix_branch(repo)
    branch_id = fb.register_branch(str(repo), "fix/widget")
    branch = fb.get_branch(branch_id)
    with pytest.raises((AttributeError, RuntimeError)):
        fb.record_validation(
            branch_id,
            branch["head_sha"],
            passed=True,
            after_insert_locked=callback,
        )
    assert _count(raw, "fix_branch_validation") == 0
    assert fb.get_branch(branch_id)["status"] == "registered"


def test_intent_before_backend_is_retryable_and_keeps_pinned_base(
    ba, repo, raw, monkeypatch
):
    real_probe = ba._candidate_from_durable_state

    def die_after_intent(_transition, _attempt):
        raise KeyboardInterrupt("crash after intent")

    monkeypatch.setattr(ba, "_candidate_from_durable_state", die_after_intent)
    with pytest.raises(KeyboardInterrupt, match="after intent"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None
    pinned_base = transition["base_sha"]
    assert transition["candidate_head_sha"] is None
    assert not ba._branch_exists(str(repo), "fix/durable")
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 0

    _commit(repo, "main-moved.txt", "new base\n", "move main after intent")
    assert _git(repo, "rev-parse", "main") != pinned_base
    monkeypatch.setattr(ba, "_candidate_from_durable_state", real_probe)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert result["base_sha"] == pinned_base
    assert _git(repo, "rev-parse", f"{result['head_sha']}^") == pinned_base


def test_candidate_row_before_worktree_cleanup_is_recovered(ba, repo, raw, monkeypatch):
    real_cleanup = ba._cleanup_author_worktree
    crashed = False

    def die_once(repo_path, worktree):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise KeyboardInterrupt("crash after candidate row")
        return real_cleanup(repo_path, worktree)

    monkeypatch.setattr(ba, "_cleanup_author_worktree", die_once)
    with pytest.raises(KeyboardInterrupt, match="candidate row"):
        _author(ba, repo)
    transition = ba.get_author_transition(str(repo), "fix/durable")
    assert transition is not None and transition["candidate_head_sha"]
    worktree = ba._author_worktree_path(transition["contract_digest"])
    assert worktree.exists()
    assert _count(raw, "branch_author_transition_candidate") == 1
    assert _count(raw, "fix_branch") == 0

    monkeypatch.setattr(ba, "_cleanup_author_worktree", real_cleanup)
    result = _author(ba, repo)
    assert result["recovered"] is True
    assert not worktree.exists()
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1


def test_finalized_replay_reproves_registry_and_provenance(ba, repo, raw):
    result = _author(ba, repo)
    raw.execute(
        "UPDATE fix_branch SET workorder_ref='different-work-order' WHERE id=?",
        (result["fix_branch_id"],),
    )
    raw.commit()
    with pytest.raises(ba.AuthoringError, match="divergent branch registry"):
        _author(ba, repo)
    assert _count(raw, "branch_authoring") == 1
    assert _count(raw, "branch_author_transition_event") == 1


def test_two_concurrent_callers_run_one_backend_and_share_one_result(
    ba, repo, raw, monkeypatch
):
    class CountingBackend:
        name = "fixture"

        def __init__(self):
            self.calls = 0

        def provenance(self):
            return {
                "backend": "fixture",
                "label": "one-call",
                "files": ["README.md"],
                "config_digest": "c" * 64,
            }

        def apply(self, worktree, _context):
            self.calls += 1
            (worktree / "README.md").write_text("one concurrent result\n")

    backend = CountingBackend()
    monkeypatch.setattr(ba, "_make_backend", lambda *_args: backend)
    start = threading.Barrier(3)
    results = []
    failures = []

    def run():
        start.wait()
        try:
            results.append(_author(ba, repo))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            failures.append(exc)

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    start.wait()
    for worker in workers:
        worker.join(timeout=15)

    assert not failures
    assert all(not worker.is_alive() for worker in workers)
    assert backend.calls == 1
    assert len(results) == 2
    assert {result["fix_branch_id"] for result in results} == {1}
    assert {result["authoring_id"] for result in results} == {1}
    assert _count(raw, "branch_author_transition") == 1
    assert _count(raw, "branch_author_transition_candidate") == 1
    assert _count(raw, "branch_author_transition_event") == 1
    assert _count(raw, "fix_branch") == _count(raw, "branch_authoring") == 1
    assert _count(raw, "branch_author_attempt") == 1
    assert _count(raw, "branch_author_attempt_event") == 1


@pytest.mark.parametrize("outcome", ["candidate", "outside_scope", "refused"])
def test_interrupted_uncommitted_draft_is_resumed_before_authoring(ba, repo, raw, monkeypatch, outcome):
    outside_scope = outcome == "outside_scope"
    original = ba.FixtureBackend.apply
    paths = []

    def interrupted(self, worktree, context):
        original(self, worktree, context)
        if outside_scope:
            (worktree / "new-regression.txt").write_text("agent draft test")
        paths.append(worktree)
        raise KeyboardInterrupt("worker stopped before commit")

    monkeypatch.setattr(ba.FixtureBackend, "apply", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _author(ba, repo)
    assert (paths[0] / "README.md").read_text() == "durable fix\n"

    def resumed(self, worktree, context):
        assert worktree == paths[0]
        assert (worktree / "README.md").read_text() == "durable fix\n"
        if outside_scope:
            assert (worktree / "new-regression.txt").read_text() == "agent draft test"

        if outcome == "refused":
            raise ba.WorkOrderRefused("unsupported premise")

    monkeypatch.setattr(ba.FixtureBackend, "apply", resumed)
    if outcome != "candidate":
        with pytest.raises(ba.AuthoringError, match="scope" if outside_scope else "refuted"):
            _author(ba, repo)
        assert _count(raw, "branch_authoring") == 0
    else:
        result = _author(ba, repo)
        assert _git(repo, "show", result["head_sha"] + ":README.md") == "durable fix"
        assert _count(raw, "branch_authoring") == 1
    assert not paths[0].exists()
