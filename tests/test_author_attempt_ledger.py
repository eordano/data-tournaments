"""Append-only execution-attempt provenance for initial branch authoring."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from bin import branch_author, dispatch
from tests.conftest import one
from tests.test_dispatch import _domain, _judge, _payload
from tests.test_fix_branches import _git, _make_repo

FIX = {"files": {"attempt.txt": "durable attempt\n"}, "label": "attempt"}


@pytest.fixture(autouse=True)
def fabric(judgement_fabric, tmp_data_home):
    dispatch.init()
    return tmp_data_home / "judgements.db"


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


def _author(
    repo: Path,
    *,
    branch_name: str = "fix/attempt",
    dispatch_id: str = "41",
    backend_config: dict | None = None,
):
    return branch_author.author_branch(
        str(repo),
        base_ref="main",
        branch_name=branch_name,
        backend="fixture",
        backend_config=backend_config or FIX,
        workorder_files=["*.txt"],
        workorder_ref="attempt-work-order",
        work_type="bug-fix",
        allow_unresolved=True,
        author_context={"WORKORDER_DISPATCH_ID": dispatch_id},
    )


def _dispatch(repo: Path, *, limit: int = 1):
    return dispatch.dispatch_domain(
        "dispatch-domain",
        repo_path=str(repo),
        base_ref="main",
        backend="fixture",
        backend_config=FIX,
        limit=limit,
    )


def test_failed_dispatch_gets_new_attempt_and_success_exposes_producer(
    fabric, repo, raw, monkeypatch
):
    _domain([_payload("first"), _payload("second")])
    _judge(fabric)

    class FailOnce:
        name = "fixture"

        def __init__(self):
            self.calls = 0

        def provenance(self):
            return {
                "backend": "fixture",
                "label": "fail-once",
                "files": ["attempt.txt"],
                "config_digest": "a" * 64,
            }

        def apply(self, worktree, _context):
            self.calls += 1
            if self.calls == 1:
                raise branch_author.AuthoringError("transient author failure")
            (worktree / "attempt.txt").write_text("second attempt won\n")

    backend = FailOnce()
    monkeypatch.setattr(branch_author, "_make_backend", lambda *_args: backend)
    first = _dispatch(repo)[0]
    assert first.outcome == dispatch.OUTCOME_FAILED
    second = _dispatch(repo)[0]
    assert second.outcome == dispatch.OUTCOME_AUTHORED
    assert backend.calls == 2

    transition = branch_author.get_author_transition(str(repo), second.branch_name)
    assert transition is not None
    attempts = branch_author.author_attempts(int(transition["id"]))
    assert [(a["ordinal"], a["dispatch_id"], a["terminal_kind"]) for a in attempts] == [
        (1, first.dispatch_id, "failed"),
        (2, second.dispatch_id, "candidate"),
    ]
    producer = attempts[1]
    candidate_attempt = one(
        fabric,
        "SELECT attempt_id FROM branch_author_transition_candidate WHERE transition_id=?",
        (transition["id"],),
    )[0]
    authoring_attempt = one(
        fabric,
        "SELECT author_attempt_id FROM branch_authoring WHERE id=?",
        (second.authoring_id,),
    )[0]
    settled = one(
        fabric,
        "SELECT author_attempt_id,author_attempt_ordinal,author_dispatch_id,"
        "author_context_digest FROM work_dispatch WHERE id=?",
        (second.dispatch_id,),
    )
    assert candidate_attempt == authoring_attempt == producer["id"]
    assert tuple(settled) == (
        producer["id"],
        2,
        second.dispatch_id,
        producer["author_context_digest"],
    )


def test_crash_after_attempt_intent_readopts_same_attempt(repo, monkeypatch):
    real_probe = branch_author._candidate_from_durable_state
    crashed = False

    def die_once(transition, attempt):
        nonlocal crashed
        if not crashed:
            crashed = True
            raise KeyboardInterrupt("crash after attempt intent")
        return real_probe(transition, attempt)

    monkeypatch.setattr(branch_author, "_candidate_from_durable_state", die_once)
    with pytest.raises(KeyboardInterrupt, match="attempt intent"):
        _author(repo)
    transition = branch_author.get_author_transition(str(repo), "fix/attempt")
    assert transition is not None
    before = branch_author.author_attempts(int(transition["id"]))
    assert len(before) == 1 and before[0]["terminal_kind"] is None

    result = _author(repo)
    after = branch_author.author_attempts(int(transition["id"]))
    assert len(after) == 1
    assert after[0]["id"] == before[0]["id"] == result["author_attempt_id"]
    assert after[0]["terminal_kind"] == "candidate"


def test_crash_after_candidate_never_records_false_failure(repo, raw, monkeypatch):
    real_record = branch_author._record_author_candidate
    crashed = False

    def record_then_die(*args, **kwargs):
        nonlocal crashed
        result = real_record(*args, **kwargs)
        if not crashed:
            crashed = True
            raise KeyboardInterrupt("crash after candidate event")
        return result

    monkeypatch.setattr(branch_author, "_record_author_candidate", record_then_die)
    with pytest.raises(KeyboardInterrupt, match="candidate event"):
        _author(repo)
    events = raw.execute(
        "SELECT kind FROM branch_author_attempt_event ORDER BY id"
    ).fetchall()
    assert [row["kind"] for row in events] == ["candidate"]
    result = _author(repo)
    assert result["author_attempt_ordinal"] == 1
    assert (
        raw.execute(
            "SELECT COUNT(*) FROM branch_author_attempt_event WHERE kind='failed'"
        ).fetchone()[0]
        == 0
    )


def test_attempt_and_events_are_immutable_and_refusal_must_match_transition(
    repo, raw, monkeypatch
):
    class Refuter:
        name = "fixture"

        def provenance(self):
            return {
                "backend": "fixture",
                "label": "refuter",
                "files": [],
                "config_digest": "b" * 64,
            }

        def apply(self, *_args):
            raise branch_author.WorkOrderRefused("false premise")

    real_make = branch_author._make_backend
    monkeypatch.setattr(branch_author, "_make_backend", lambda *_args: Refuter())
    with pytest.raises(branch_author.WorkOrderRefused) as refusal:
        _author(repo, branch_name="fix/refuted")
    first = branch_author.get_author_transition(str(repo), "fix/refuted")
    assert first is not None
    first_attempt = branch_author.author_attempts(int(first["id"]))[0]

    monkeypatch.setattr(branch_author, "_make_backend", real_make)
    real_probe = branch_author._candidate_from_durable_state
    monkeypatch.setattr(
        branch_author,
        "_candidate_from_durable_state",
        lambda *_args: (_ for _ in ()).throw(KeyboardInterrupt("intent only")),
    )
    with pytest.raises(KeyboardInterrupt, match="intent only"):
        _author(repo, branch_name="fix/other", dispatch_id="42")
    second = branch_author.get_author_transition(str(repo), "fix/other")
    assert second is not None
    second_attempt = branch_author.author_attempts(int(second["id"]))[0]
    monkeypatch.setattr(branch_author, "_candidate_from_durable_state", real_probe)

    with pytest.raises(sqlite3.IntegrityError, match="does not match"):
        raw.execute(
            "INSERT INTO branch_author_attempt_event(attempt_id,kind,refusal_id,"
            "detail,evidence_digest) VALUES (?,'refused',?,?,?)",
            (
                second_attempt["id"],
                refusal.value.refusal_id,
                "borrowed refusal",
                hashlib.sha256(b"borrowed refusal").hexdigest(),
            ),
        )
    raw.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        raw.execute(
            "UPDATE branch_author_attempt SET ordinal=9 WHERE id=?",
            (first_attempt["id"],),
        )
    raw.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        raw.execute(
            "DELETE FROM branch_author_attempt_event WHERE attempt_id=?",
            (first_attempt["id"],),
        )
    raw.rollback()


def test_open_v1_transition_readopts_exact_full_context_and_rejects_new_dispatch(
    repo, raw
):
    context = branch_author._validated_author_context({"WORKORDER_DISPATCH_ID": "41"})
    _encoded, full_digest = branch_author._context_json_and_digest(context)
    impl = branch_author._make_backend("fixture", FIX)
    provenance = {**impl.provenance(), "workorder_files": ["*.txt"]}
    repo_path = str(repo.resolve())
    base_sha = _git(repo, "rev-parse", "main")
    contract, digest = branch_author._author_contract(
        repo_path=repo_path,
        branch_name="fix/legacy-open",
        base_ref="main",
        base_sha=base_sha,
        backend="fixture",
        requested_workorder_ref="legacy-work-order",
        stored_workorder_ref="legacy-work-order",
        finding=None,
        allow_unresolved=True,
        work_type="bug-fix",
        workorder_files=["*.txt"],
        provenance=provenance,
        author_context_digest=full_digest,
        contract_version=1,
    )
    raw.execute("DROP TRIGGER branch_author_transition_v2_only")
    raw.execute(
        "INSERT INTO branch_author_transition(repo_path,branch_name,base_ref,base_sha,"
        "backend,requested_workorder_ref,stored_workorder_ref,finding_id,"
        "allow_unresolved,work_type,workorder_files,provenance,author_context_digest,"
        "contract_digest,contract_version) VALUES (?,?,?,?,?,?,?,NULL,?,?,?,?,?,?,1)",
        (
            repo_path,
            "fix/legacy-open",
            "main",
            base_sha,
            "fixture",
            "legacy-work-order",
            "legacy-work-order",
            1,
            "bug-fix",
            json.dumps(contract["workorder_files"]),
            json.dumps(provenance, sort_keys=True, separators=(",", ":")),
            full_digest,
            digest,
        ),
    )
    raw.commit()
    transition = branch_author.get_author_transition(repo_path, "fix/legacy-open")
    exact = branch_author._prepare_author_attempt(transition, context)
    assert exact["contract_version"] == 1
    assert exact["dispatch_id"] == 41
    with pytest.raises(branch_author.AuthoringError, match="legacy.*context changed"):
        branch_author._prepare_author_attempt(
            transition, {"WORKORDER_DISPATCH_ID": "42"}
        )


def test_module_cli_defines_attempt_state_machine_before_main(
    tmp_data_home, repo, tmp_path
):
    config = tmp_path / "author.json"
    config.write_text(
        json.dumps(
            {
                "base_ref": "main",
                "branch_name": "fix/cli-attempt",
                "backend": "fixture",
                "backend_config": FIX,
                "files": ["*.txt"],
                "workorder_ref": "cli-work-order",
                "work_type": "bug-fix",
                "author_context": {"WORKORDER_DISPATCH_ID": "41"},
            }
        )
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "bin.branch_author",
            "author",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--allow-unresolved",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["author_attempt_id"] >= 1
    assert result["author_dispatch_id"] == 41


def test_authored_attempt_cannot_be_attached_to_another_dispatch(fabric, repo):
    _domain([_payload("first"), _payload("second")])
    _judge(fabric)
    authored = _dispatch(repo)[0]
    assert authored.outcome == dispatch.OUTCOME_AUTHORED

    domain_id, _name = dispatch._resolve_domain("dispatch-domain")
    other = next(
        entry
        for entry in dispatch.queue("dispatch-domain")
        if entry.key != authored.key
    )
    other_branch = dispatch.branch_name_for(other, domain_id=domain_id)
    claim = dispatch._claim(
        domain_id,
        other,
        rubric=None,
        branch_name=other_branch,
        workorder_ref=other.item_id,
    )
    assert claim.dispatch_id is not None
    with pytest.raises(sqlite3.IntegrityError, match="does not match"):
        dispatch._resolve(
            claim.dispatch_id,
            outcome=dispatch.OUTCOME_AUTHORED,
            branch_name=other_branch,
            fix_branch_id=authored.fix_branch_id,
            authoring_id=authored.authoring_id,
            author_attempt_id=authored.author_attempt_id,
            author_attempt_ordinal=authored.author_attempt_ordinal,
            author_dispatch_id=authored.author_dispatch_id,
            author_context_digest=authored.author_context_digest,
        )
    row = one(
        fabric,
        "SELECT outcome,author_attempt_id FROM work_dispatch WHERE id=?",
        (claim.dispatch_id,),
    )
    assert tuple(row) == (dispatch.OUTCOME_CLAIMED, None)


def test_candidate_record_error_keeps_dispatch_claim_for_exact_recovery(
    fabric, repo, monkeypatch
):
    _domain([_payload("first"), _payload("second")])
    _judge(fabric)
    real_record = branch_author._record_author_candidate
    failed_once = False

    def record_then_report_error(*args, **kwargs):
        nonlocal failed_once
        result = real_record(*args, **kwargs)
        if not failed_once:
            failed_once = True
            raise branch_author.AuthoringError("error after durable candidate")
        return result

    monkeypatch.setattr(
        branch_author, "_record_author_candidate", record_then_report_error
    )
    with pytest.raises(branch_author.AuthoringError, match="durable candidate"):
        _dispatch(repo)
    row = one(
        fabric,
        "SELECT id,outcome FROM work_dispatch ORDER BY id LIMIT 1",
    )
    assert row["outcome"] == dispatch.OUTCOME_CLAIMED
    dispatch_id = row["id"]

    monkeypatch.setattr(branch_author, "_record_author_candidate", real_record)
    recovered = dispatch.dispatch_domain(
        "dispatch-domain",
        repo_path=str(repo),
        base_ref="main",
        backend="fixture",
        backend_config=FIX,
        limit=1,
        recover_unresolved=True,
    )[0]
    assert recovered.outcome == dispatch.OUTCOME_AUTHORED
    assert recovered.dispatch_id == dispatch_id
