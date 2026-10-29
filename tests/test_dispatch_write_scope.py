"""Write-scope handoff from judged WorkOrders to branch authoring."""
from __future__ import annotations

from types import SimpleNamespace

from bin import branch_author, dispatch, swiss
from bin.workorder import TournamentStanding


_MISSING = object()


def _payload(title: str, files=_MISSING) -> dict:
    order = {"title": title, "work_type": "bug-fix"}
    if files is not _MISSING:
        order["files"] = files
    return {"kind": "work-order", "title": title, "work_order": order}


def _settled_pool(*payloads: dict) -> swiss.Pool:
    items = [swiss.item_from_payload(payload) for payload in payloads]
    pool = swiss.new_pool(items, rubric_id="write-scope", rubric_version=1)
    swiss.record(
        pool,
        round=1,
        item_a=items[0].id,
        item_b=items[1].id,
        verdict="a-wins-big",
    )
    return pool


def test_queue_carries_canonical_scope_and_serializes_it():
    pool = _settled_pool(
        _payload("source", ["src/main.py", "test/", "test/"]),
        _payload("docs", ["docs/**/*.md"]),
    )

    entries = dispatch.queue_from_pool(pool, pool_id="scope-pool")
    by_title = {entry.title: entry for entry in entries}

    assert by_title["source"].workorder_files == ["src/main.py", "test/"]
    assert by_title["docs"].workorder_files == ["docs/**/*.md"]
    assert by_title["source"].to_dict()["workorder_files"] == [
        "src/main.py",
        "test/",
    ]


def test_missing_and_explicit_empty_files_both_authorize_nothing():
    assert dispatch.workorder_files_of(_payload("missing")) == []
    assert dispatch.workorder_files_of(_payload("empty", [])) == []


def test_dispatch_passes_entry_scope_unchanged_to_authoring(monkeypatch):
    standing = TournamentStanding(
        points=3,
        played=1,
        rank=1,
        rounds=1,
        pool_id="scope-pool",
        pair_keys=["a" * 64],
    )
    entry = dispatch.QueueEntry(
        key="b" * 64,
        item_id="work-order-1",
        rank=1,
        work_type="bug-fix",
        destination=dispatch.DEST_BRANCH_AUTHOR,
        title="scoped change",
        standing=standing,
        workorder_files=["src/", "test/**/*.py"],
        payload=_payload("scoped change", ["src/", "test/**/*.py"]),
    )
    seen = {}

    monkeypatch.setattr(dispatch, "init", lambda: None)
    monkeypatch.setattr(
        dispatch,
        "_load",
        lambda *_args, **_kwargs: (
            7,
            "scope-domain",
            SimpleNamespace(rubric_id="write-scope", rubric_version=1),
        ),
    )
    monkeypatch.setattr(
        dispatch, "queue_from_pool", lambda *_args, **_kwargs: [entry]
    )
    monkeypatch.setattr(dispatch, "_require_repo_for", lambda *_args: None)
    monkeypatch.setattr(
        dispatch,
        "_claim",
        lambda *_args, **_kwargs: dispatch.Claim(
            dispatch.OUTCOME_CLAIMED, dispatch_id=9
        ),
    )
    monkeypatch.setattr(dispatch, "_resolve", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(branch_author, "refusals", lambda *_args: [])

    def observed_author(*_args, **kwargs):
        seen.update(kwargs)
        return {
            "base_sha": "c" * 40,
            "head_sha": "d" * 40,
            "fix_branch_id": 10,
            "authoring_id": 11,
            "author_attempt_id": 12,
            "author_attempt_ordinal": 1,
            "author_dispatch_id": 9,
            "author_context_digest": "e" * 64,
        }

    monkeypatch.setattr(branch_author, "author_branch", observed_author)

    records = dispatch._dispatch_domain_unlocked(
        "scope-domain",
        repo_path="/unused/repo",
        base_ref="main",
        backend="fixture",
        backend_config={"files": {"src/fix.py": "fixed\n"}},
    )

    assert seen["workorder_files"] == ["src/", "test/**/*.py"]
    assert seen["workorder_ref"] == entry.item_id
    assert records[0].outcome == dispatch.OUTCOME_AUTHORED
    assert records[0].author_attempt_id == 12
    assert records[0].author_attempt_ordinal == 1
    assert records[0].author_dispatch_id == 9
    assert records[0].author_context_digest == "e" * 64
