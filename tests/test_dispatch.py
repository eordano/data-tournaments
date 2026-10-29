"""bin/dispatch.py, settled standing -> implementation queue. Pool-level tests use a hand-built ``swiss.Pool`` with hand-recorded verdicts so ordering/skipping/routing are pinned against values computed by hand; fabric-level tests use a real judgements.db, ``judgement.write_judgement`` and a throwaway git repo, so 'dispatch authors a branch' means a commit exists."""

from __future__ import annotations

import json
import sqlite3
import stat
from dataclasses import replace
import subprocess
from pathlib import Path

import pytest

from bin import branch_author, dispatch, generate_cards, swiss
from tests.conftest import (
    assert_append_only,
    enqueue_round,
    one,
    pending_rows,
    resolve_pending,
    wheel_domain,
)
from tests.test_fix_branches import _env, _git


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        env=_env(),
        check=True,
    )
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base")
    return repo


def _branches(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return [b for b in out.splitlines() if b]


def _stub_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _payload(
    title: str,
    work_type: str = "bug-fix",
    priority: str = "P2",
    files: list[str] | None = None,
) -> dict:
    """A work-order judge payload in the shape bin/generate_cards writes."""
    return {
        "kind": "work-order",
        "title": title,
        "body": f"# {title}",
        "source_ref": f"ref-{title}",
        "work_order": {
            "title": title,
            "goal": "goal",
            "plan": "plan",
            "work_type": work_type,
            "priority": priority,
            "files": list(files if files is not None else ["*.py", "*.txt"]),
        },
    }


def _pool(payloads, rubric="pair-wheel-v2", version=1):
    items = [swiss.item_from_payload(p) for p in payloads]
    pool = swiss.new_pool(items, rubric_id=rubric, rubric_version=version)
    return pool, [i.id for i in items]


def _by_title(pool, title: str) -> str:
    for item_id, item in pool.items.items():
        if item.payload.get("title") == title:
            return item_id
    raise AssertionError(f"no item titled {title!r} in the pool")


class TestQueueOrdering:
    def test_order_is_the_points_table_not_the_self_assessed_priority(self):
        payloads = [
            _payload("a", priority="P0"),
            _payload("b", priority="P0"),
            _payload("c", priority="P3"),
            _payload("d", priority="P3"),
        ]
        pool, ids = _pool(payloads)
        a, b, c, d = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")
        swiss.record(pool, round=1, item_a=c, item_b=d, verdict="tie")
        swiss.record(pool, round=2, item_a=a, item_b=c, verdict="b-wins-big")
        swiss.record(pool, round=2, item_a=b, item_b=d, verdict="a-wins")

        entries = dispatch.queue_from_pool(pool, pool_id="unit")
        assert [e.points for e in entries] == [4, 3, 3, 1], (
            "hand-computed: c = 1 (draw) + 3 (win); a = 3 + 0; b = 0 + 3; d = 1 + 0"
        )
        assert [e.rank for e in entries] == [1, 2, 3, 4]
        assert entries[0].item_id == c
        assert entries[0].title == "c"
        assert entries[-1].title == "d"
        expected_tie = sorted([a, b])
        assert [e.item_id for e in entries[1:3]] == expected_tie

        priorities = [e.payload["work_order"]["priority"] for e in entries]
        assert priorities[0] == "P3", (
            "the item the comparisons put first is one the model scored P3; "
            "dispatching on the self-assessed field would have inverted this"
        )

    def test_an_unplayed_item_carries_no_position_and_is_skipped(self):
        pool, ids = _pool([_payload("a"), _payload("b"), _payload("late")])
        a, b, late = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")

        table = swiss.standings(pool)
        assert {s.item_id for s in table} == {a, b, late}
        assert [s.rank for s in table if s.item_id == late] == [0]

        entries = dispatch.queue_from_pool(pool)
        assert [e.item_id for e in entries] == [a, b]
        assert late not in [e.item_id for e in entries], (
            "an item that has played nothing has no standing to dispatch on"
        )

    def test_a_discarded_item_is_never_dispatched_even_after_winning(self):
        pool, ids = _pool([_payload("a"), _payload("b"), _payload("c")])
        a, b, c = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")
        swiss.record(pool, round=2, item_a=a, item_b=c, verdict="discard-a")

        assert a in pool.discarded and c not in pool.discarded, (
            "discard-a ejects A alone; C stays in the pool on its own merits"
        )
        assert any(r.outcome == swiss.OUTCOME_A for r in pool.results), (
            "the win it earned in round one is still in the pool's results"
        )
        entries = dispatch.queue_from_pool(pool)
        assert [e.item_id for e in entries] == [b], (
            "a discard leaves the pool: it does not score zero and it does "
            "not reach the implementation queue"
        )

    def test_limit_takes_the_top_of_the_table(self):
        pool, ids = _pool([_payload(t) for t in "abcd"])
        a, b, c, d = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")
        swiss.record(pool, round=1, item_a=c, item_b=d, verdict="a-wins-big")
        entries = dispatch.queue_from_pool(pool, limit=2)
        assert [e.rank for e in entries] == [1, 2]
        assert {e.points for e in entries} == {3}

    def test_standing_carried_is_the_tournament_standing(self):
        pool, ids = _pool([_payload("a"), _payload("b"), _payload("c")])
        a, b, c = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")
        swiss.record(pool, round=2, item_a=a, item_b=c, verdict="tie")

        entry = dispatch.queue_from_pool(pool, pool_id="pool-7")[0]
        assert entry.item_id == a
        assert entry.standing.points == 4 and entry.standing.played == 2
        assert entry.standing.rank == 1
        assert entry.standing.rounds == 2, "three entrants play ceil(log2 3) rounds"
        assert entry.standing.pool_id == "pool-7"

        expected = {
            swiss.pair_key(pool.content(a), pool.content(b), "pair-wheel-v2", 1),
            swiss.pair_key(pool.content(a), pool.content(c), "pair-wheel-v2", 1),
        }
        assert set(entry.standing.pair_keys) == expected, (
            "the standing carries the same pair keys the no-rematch rule uses"
        )


class TestWorkTypeRouting:
    def test_an_investigation_at_the_top_is_routed_not_authored(self):
        pool, ids = _pool(
            [
                _payload("dig", work_type="investigation"),
                _payload("fix", work_type="bug-fix"),
            ]
        )
        dig, fix = ids
        swiss.record(pool, round=1, item_a=dig, item_b=fix, verdict="a-wins-big")
        entries = dispatch.queue_from_pool(pool)
        assert entries[0].item_id == dig and entries[0].rank == 1
        assert entries[0].destination == dispatch.DEST_HUMAN_QUEUE
        assert entries[1].destination == dispatch.DEST_BRANCH_AUTHOR


@pytest.fixture
def fabric(judgement_fabric, tmp_data_home):
    dispatch.init()
    return tmp_data_home / "judgements.db"


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_repo(tmp_path)


def _domain(payloads, name="dispatch-domain"):
    domain_id = wheel_domain(name)
    enqueue_round(domain_id, payloads)
    return domain_id, name


def _domain_id() -> int:
    return dispatch._resolve_domain("dispatch-domain")[0]


def _judged_pair(fabric):
    """The test domain with items a and b, a beating b."""
    _domain([_payload("a"), _payload("b")])
    _judge(fabric)


def _dispatch(repo, **kwargs):
    """dispatch_domain over the test domain from ``repo``'s main; the fixture backend with per-item files unless a backend is named."""
    if "backend" not in kwargs:
        kwargs = {
            "backend": "fixture",
            "backend_config_for": _per_item_config,
            **kwargs,
        }
    return dispatch.dispatch_domain(
        "dispatch-domain", repo_path=str(repo), base_ref="main", **kwargs
    )


def _dispatch_cmd(repo, stub, **kwargs):
    """``_dispatch`` on the command backend running ``stub``."""
    return _dispatch(
        repo, backend="command", backend_config={"argv": [str(stub)]}, **kwargs
    )


def _dispatch_killed(repo, exc):
    """A fixture-backend dispatch whose backend raises ``exc`` on the first item."""

    def _killed(*args, **kwargs):
        raise exc

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(branch_author, "author_branch", _killed)
        with pytest.raises(type(exc)):
            _dispatch(repo, backend="fixture", backend_config=FIXTURE_FILES)


def _claim(domain_id, entry, branch_name):
    return dispatch._claim(
        domain_id,
        entry,
        rubric=None,
        branch_name=branch_name,
        workorder_ref=entry.item_id,
    )


def _run_cli(repo, backend, config=None):
    """``dispatch.py run`` over the test domain from ``repo``'s main; ``config`` is the backend's JSON, written beside ``repo``."""
    argv = [
        "run",
        "--domain",
        "dispatch-domain",
        "--repo",
        str(repo),
        "--base-ref",
        "main",
        "--backend",
        backend,
    ]
    if config is not None:
        path = repo.parent / "backend.json"
        path.write_text(json.dumps(config))
        argv += ["--backend-config", str(path)]
    return dispatch.main(argv)


def _pending(db_path):
    return pending_rows(db_path, status="pending")


def _judge(db_path, losers=()):
    """Resolve every open pair; any title in ``losers`` loses its match."""
    resolve_pending(
        _pending(db_path),
        lambda p: "b-wins-big" if p["card_a"].get("title") in losers else "a-wins-big",
    )


def _authoring_count(fabric) -> int:
    return one(fabric, "SELECT COUNT(*) FROM branch_authoring")[0]


def _refuses_updates(conn, columns):
    for column, value in columns:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(f"UPDATE work_dispatch SET {column}=?", (value,))


FIXTURE_FILES = {"files": {"fix.py": "FIXED = True\n"}, "label": "unit-fix"}


def _per_item_config(entry):
    return {
        "files": {f"fix-{entry.key[:8]}.py": f"{entry.title}\n"},
        "label": entry.title,
    }


class TestDispatchDomain:
    def test_authors_every_settled_item_in_standings_order(self, fabric, repo):
        _domain(
            [
                _payload("loser", priority="P0"),
                _payload("w1", priority="P3"),
                _payload("w2", priority="P3"),
                _payload("l2", priority="P3"),
            ]
        )
        _judge(fabric, losers=("loser",))

        records = _dispatch(repo)
        assert [r.outcome for r in records] == [dispatch.OUTCOME_AUTHORED] * 4
        assert [r.rank for r in records] == [1, 2, 3, 4]
        assert all(r.work_type == "bug-fix" for r in records)
        assert all(r.destination == dispatch.DEST_BRANCH_AUTHOR for r in records)

        titles = [r.title for r in records]
        assert titles.index("loser") > 0, (
            "the item the judge put down ranks below the ones it lost to, "
            "however the model scored it"
        )

        base = _git(repo, "rev-parse", "main")
        for record in records:
            head = _git(repo, "rev-parse", record.branch_name)
            assert _git(repo, "rev-parse", f"{head}^") == base
            files = _git(repo, "show", "--name-only", "--format=", head)
            assert files == f"fix-{record.key[:8]}.py"

        ledger = dispatch.dispatched("dispatch-domain")
        assert len(ledger) == 4
        assert [r["standing_rank"] for r in ledger] == [1, 2, 3, 4]
        points = [r["points"] for r in ledger]
        assert points == sorted(points, reverse=True)
        assert [r["workorder_ref"] for r in ledger] == [r.item_id for r in records], (
            "the ledger names the ITEM, not the domain every item shares"
        )
        assert len({r["workorder_ref"] for r in ledger}) == 4
        assert all(r["destination"] == "branch-author" for r in ledger)
        assert all(r["fix_branch_id"] for r in ledger)
        assert all(r["outcome"] == "authored" for r in ledger)

        for record in records:
            rows = branch_author.get_authoring(record.fix_branch_id)
            assert len(rows) == 1 and rows[0]["workorder_ref"] == record.item_id

    def test_dispatching_twice_does_not_author_twice(self, fabric, repo):
        _judged_pair(fabric)
        first = _dispatch(repo)
        assert [r.outcome for r in first] == [dispatch.OUTCOME_AUTHORED] * 2
        branches = sorted(_branches(repo))
        authoring = _authoring_count(fabric)

        second = _dispatch(repo)
        assert [r.outcome for r in second] == [dispatch.OUTCOME_ALREADY_DISPATCHED] * 2
        assert [r.dispatch_id for r in second] == [None, None]
        assert sorted(_branches(repo)) == branches, "no second branch"
        assert _authoring_count(fabric) == authoring
        assert len(dispatch.dispatched("dispatch-domain")) == 2

        keys = {r.key for r in first}
        assert dispatch.claimed_keys(_domain_id()) == keys

    def test_a_non_authorable_type_reaches_a_person_and_blocks_nobody(
        self, fabric, repo
    ):
        _domain(
            [
                _payload("dig", work_type="investigation"),
                _payload("fix", work_type="bug-fix"),
                {"kind": "work-order", "title": "bare", "body": "no work order"},
                _payload("feat", work_type="feature"),
            ]
        )
        _judge(fabric)
        records = _dispatch(repo)
        by_title = {r.title: r for r in records}
        assert len(records) == 4

        assert by_title["dig"].outcome == dispatch.OUTCOME_ROUTED_TO_HUMAN
        assert by_title["dig"].destination == dispatch.DEST_HUMAN_QUEUE
        assert by_title["dig"].branch_name == ""
        assert by_title["bare"].outcome == dispatch.OUTCOME_ROUTED_TO_HUMAN
        assert by_title["bare"].work_type == ""
        assert by_title["fix"].outcome == dispatch.OUTCOME_AUTHORED
        assert by_title["feat"].outcome == dispatch.OUTCOME_AUTHORED

        assert sorted(_branches(repo)) == sorted(
            ["main", by_title["fix"].branch_name, by_title["feat"].branch_name]
        ), "an investigation must not silently become an empty commit"

        refusals = branch_author.refusals()
        assert sorted(r["work_type"] for r in refusals) == [
            "(undeclared)",
            "investigation",
        ]
        assert all(r["disposition"] == "route-to-human" for r in refusals)
        assert by_title["dig"].refusal_id in [r["id"] for r in refusals]
        assert branch_author.refusals(workorder_ref=by_title["dig"].item_id), (
            "a refusal names the item a person has to pick up, not its domain"
        )

    def test_an_authoring_failure_does_not_block_the_rest_and_is_retryable(
        self, fabric, repo, tmp_path
    ):
        stub = _stub_script(
            tmp_path / "author.sh",
            (
                'if [ "$WORKORDER_TITLE" = "poison" ]; then exit 7; fi\n'
                'printf "%s\\n" "$WORKORDER_WORK_TYPE rank $WORKORDER_RANK" '
                "> authored.txt\n"
            ),
        )
        _domain([_payload("poison"), _payload("clean")])
        _judge(fabric, losers=("clean",))

        records = _dispatch_cmd(repo, stub)
        by_title = {r.title: r for r in records}
        assert by_title["poison"].rank == 1
        assert by_title["poison"].outcome == dispatch.OUTCOME_FAILED
        assert "exited 7" in by_title["poison"].detail
        assert by_title["clean"].outcome == dispatch.OUTCOME_AUTHORED
        assert by_title["poison"].branch_name not in _branches(repo)
        assert by_title["clean"].branch_name in _branches(repo)

        domain_id = _domain_id()
        assert by_title["poison"].key not in dispatch.claimed_keys(domain_id), (
            "nothing was authored, so the failed item is retryable"
        )
        again = _dispatch_cmd(repo, stub)
        outcomes = {r.title: r.outcome for r in again}
        assert outcomes["poison"] == dispatch.OUTCOME_FAILED
        assert outcomes["clean"] == dispatch.OUTCOME_ALREADY_DISPATCHED
        assert len(dispatch.dispatched("dispatch-domain")) == 3

    def test_backend_refutation_routes_to_human_and_continues(
        self, fabric, repo, tmp_path
    ):
        writer = tmp_path / "private-refusal.py"
        writer.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib\n"
            "path = pathlib.Path(os.environ['CAMPAIGN_HOST_REFUSAL_CONTROL'])\n"
            "path.write_text(json.dumps({'status': 'refuted', "
            "'reason': 'named subsystem is absent', "
            "'nonce': os.environ['CAMPAIGN_HOST_REFUSAL_NONCE']}))\n"
        )
        writer.chmod(0o755)
        stub = _stub_script(
            tmp_path / "author-or-refuse.sh",
            'if [ "$WORKORDER_TITLE" = "false-premise" ]; then\n'
            f"  {writer}\n"
            "  exit 78\n"
            "fi\n"
            'printf "authored\n" > authored.txt\n',
        )
        _domain([_payload("false-premise"), _payload("real-fix")])
        _judge(fabric, losers=("real-fix",))

        records = _dispatch(
            repo,
            backend="command",
            backend_config={
                "argv": [str(stub)],
                "refusal_exit_code": branch_author.COMMAND_REFUSAL_EXIT_CODE,
            },
        )
        by_title = {record.title: record for record in records}
        refused = by_title["false-premise"]
        assert refused.outcome == dispatch.OUTCOME_ROUTED_TO_HUMAN
        assert refused.destination == dispatch.DEST_HUMAN_QUEUE
        assert "named subsystem is absent" in refused.detail
        assert refused.branch_name not in _branches(repo)
        assert by_title["real-fix"].outcome == dispatch.OUTCOME_AUTHORED
        assert by_title["real-fix"].branch_name in _branches(repo)
        ledger = branch_author.refusals(refused.item_id)
        assert len(ledger) == 1
        assert ledger[0]["id"] == refused.refusal_id
        assert "backend refuted" in ledger[0]["detail"]

        domain_id = _domain_id()
        assert refused.key in dispatch.claimed_keys(domain_id), (
            "a disproven immutable work order must not be re-run on every retry"
        )

    def test_archived_refusal_bypasses_a_legacy_failed_retry(
        self, fabric, repo, tmp_path
    ):
        failed = _stub_script(tmp_path / "failed.sh", "exit 7\n")
        never_run = _stub_script(tmp_path / "never-run.sh", "exit 99\n")
        _domain([_payload("false-premise"), _payload("real-fix")])
        _judge(fabric, losers=("real-fix",))

        first = _dispatch_cmd(repo, failed)
        false = next(record for record in first if record.title == "false-premise")
        assert false.outcome == dispatch.OUTCOME_FAILED
        refusal_id = branch_author.route_to_human(
            "bug-fix",
            workorder_ref=false.item_id,
            detail="legacy failed work_dispatch archived as a refuted contract",
        )

        retried = _dispatch_cmd(repo, never_run)
        false_retry = next(
            record for record in retried if record.title == "false-premise"
        )
        assert false_retry.outcome == dispatch.OUTCOME_ROUTED_TO_HUMAN
        assert false_retry.refusal_id == refusal_id
        assert "previously routed to human" in false_retry.detail

    def test_an_unjudged_domain_dispatches_nothing(self, fabric, repo):
        _domain([_payload("a"), _payload("b")])
        assert _dispatch(repo, backend="fixture", backend_config=FIXTURE_FILES) == []
        assert _branches(repo) == ["main"]

    def test_a_discarded_winner_is_not_dispatched_from_the_fabric(self, fabric, repo):
        _domain([_payload("a"), _payload("b"), _payload("c"), _payload("d")])
        rows = _pending(fabric)
        first, second = (json.loads(r["trace_payload"]) for r in rows[:2])
        resolve_pending(rows[:1], "discard-a")
        resolve_pending(rows[1:2], "a-wins-big")
        records = _dispatch(repo)
        dispatched_titles = {r.title for r in records}
        assert first["card_a"]["title"] not in dispatched_titles
        assert first["card_b"]["title"] not in dispatched_titles
        assert dispatched_titles == {
            second["card_a"]["title"],
            second["card_b"]["title"],
        }


class TestCli:
    def test_run_command_authors_and_logs(self, fabric, repo, capsys):
        _judged_pair(fabric)
        assert _run_cli(repo, "fixture", FIXTURE_FILES) == 0
        rows = json.loads(capsys.readouterr().out)
        assert [r["outcome"] for r in rows] == ["authored", "authored"]

        assert dispatch.main(["log", "--domain", "dispatch-domain"]) == 0
        logged = json.loads(capsys.readouterr().out)
        assert len(logged) == 2

    def test_unknown_domain_exits_nonzero(self, fabric, capsys):
        assert dispatch.main(["queue", "--domain", "nope"]) == 1
        assert "no domain" in capsys.readouterr().err


def _harness_repo(root: Path) -> Path:
    """A repo whose main carries the red/green scripts a validation runs."""
    repo = _make_repo(root)
    _stub_script(repo / "red.sh", "echo 'RED 1/1'\n")
    _stub_script(repo / "green.sh", "echo 'GREEN 2/2'\n")
    _git(repo, "add", "red.sh", "green.sh")
    _git(repo, "commit", "-m", "harness")
    return repo


def _harness_dispatch(fabric, tmp_path):
    """The judged pair dispatched from a harness repo; returns rank one's record."""
    repo = _harness_repo(tmp_path / "harness")
    _judged_pair(fabric)
    return _dispatch(repo)[0]


def _validate_cli(record, tmp_path, *extra) -> int:
    from bin import fix_branches

    return fix_branches.main(
        [
            "validate",
            "--id",
            str(record.fix_branch_id),
            "--red-cmd",
            "./red.sh",
            "--green-cmd",
            "./green.sh",
            "--scratch-dir",
            str(tmp_path / "scratch"),
            *extra,
        ]
    )


class TestOnlyDecidedMatchesEarnAPosition:
    def test_a_skip_only_item_has_no_position_and_is_not_dispatched(self):
        pool, ids = _pool([_payload(t) for t in "abc"])
        a, b, c = ids
        swiss.record(pool, round=1, item_a=a, item_b=b, verdict="a-wins-big")
        swiss.record(
            pool,
            round=2,
            item_a=c,
            item_b=a,
            verdict="a-lean-both-invalid",
            default_outcome=swiss.OUTCOME_SKIP,
        )

        table = {row.item_id: row for row in swiss.standings(pool)}
        assert (table[c].played, table[c].points, table[c].rank) == (0, 0, 0), (
            swiss.A_SKIP_MUST_NOT_AWARD_A_RANK_SO_IT_TAKES_THE_SAME_PATH_A_BYE_TAKES
        )
        assert dispatch.decided_matches(table[c]) == 0

        entries = dispatch.queue_from_pool(pool)
        assert c not in [e.item_id for e in entries], (
            "an item whose only comparison was skipped established nothing "
            "and must not be dispatched on a rank it got for free"
        )
        assert sorted(e.item_id for e in entries) == sorted([a, b])

    def test_a_decided_match_beside_a_skip_still_counts(self):
        pool, ids = _pool([_payload(t) for t in "abc"])
        a, b, c = ids
        swiss.record(pool, round=1, item_a=a, item_b=c, verdict="a-wins")
        swiss.record(
            pool,
            round=2,
            item_a=c,
            item_b=b,
            verdict="nonsense",
            default_outcome=swiss.OUTCOME_SKIP,
        )

        entry = [e for e in dispatch.queue_from_pool(pool) if e.item_id == c][0]
        assert entry.played == 1, (
            "the decided pairing is the only one the standing reports; the "
            "skipped one established nothing about either side"
        )
        assert entry.points == 0


class TestRubricSelection:
    def test_the_arbitrary_fallback_never_authors(self, fabric, repo):
        _judged_pair(fabric)
        with pytest.raises(ValueError, match="ordering nobody asked for"):
            _dispatch(
                repo,
                backend="fixture",
                backend_config=FIXTURE_FILES,
                rubric="no-such-rubric",
            )
        assert _branches(repo) == ["main"]
        assert dispatch.dispatched("dispatch-domain") == []


class TestRepoIsValidatedBeforeAnythingIsClaimed:
    def test_a_missing_repo_claims_nothing_at_all(self, fabric):
        _domain(
            [
                _payload("dig", work_type="investigation"),
                _payload("fix", work_type="bug-fix"),
            ]
        )
        _judge(fabric)
        with pytest.raises(ValueError, match="got no repo_path"):
            dispatch.dispatch_domain("dispatch-domain")
        assert dispatch.dispatched("dispatch-domain") == [], (
            "the human-destined item ahead of the authorable one must not be "
            "claimed by a run that cannot finish"
        )
        assert branch_author.refusals() == []

    def test_a_repo_that_is_not_a_repo_claims_nothing(self, fabric, tmp_path):
        _judged_pair(fabric)
        empty = tmp_path / "not-a-repo"
        empty.mkdir()
        with pytest.raises(ValueError, match="cannot author from"):
            dispatch.dispatch_domain(
                "dispatch-domain",
                repo_path=str(empty),
                base_ref="main",
                backend="fixture",
                backend_config=FIXTURE_FILES,
            )
        assert dispatch.dispatched("dispatch-domain") == []

    def test_a_base_ref_that_names_no_commit_claims_nothing(self, fabric, repo):
        _judged_pair(fabric)
        with pytest.raises(ValueError, match="cannot author from 'no-such-ref'"):
            dispatch.dispatch_domain(
                "dispatch-domain",
                repo_path=str(repo),
                base_ref="no-such-ref",
                backend="fixture",
                backend_config=FIXTURE_FILES,
            )
        assert dispatch.dispatched("dispatch-domain") == [], (
            "a base ref that resolves nowhere fails on EVERY item, so it is "
            "refused before the first one is claimed"
        )

    def test_a_domain_with_only_human_items_needs_no_repo(self, fabric):
        _domain(
            [
                _payload("dig", work_type="investigation"),
                _payload("dig2", work_type="investigation"),
            ]
        )
        _judge(fabric)
        records = dispatch.dispatch_domain("dispatch-domain")
        assert [r.outcome for r in records] == [dispatch.OUTCOME_ROUTED_TO_HUMAN] * 2


class TestTheClaimIsTakenBeforeTheBackendRuns:
    def test_a_failed_beat_releases_the_claim(self, fabric, repo, tmp_path):
        stub = _stub_script(tmp_path / "boom.sh", "exit 9\n")
        _judged_pair(fabric)
        records = _dispatch_cmd(repo, stub)
        assert {r.outcome for r in records} == {dispatch.OUTCOME_FAILED}
        domain_id = _domain_id()
        assert dispatch.claimed_keys(domain_id) == set()
        assert [r["outcome"] for r in dispatch.dispatched("dispatch-domain")] == [
            "failed",
            "failed",
        ]


class TestTheQueueIsRereadInsideTheLoop:
    def test_an_item_discarded_mid_run_is_never_authored(self, fabric, repo):
        _domain([_payload(t) for t in "abcd"])
        _judge(fabric)
        assert generate_cards.advance_round(_domain_id())["status"] == "drawn"
        open_rows = _pending(fabric)
        assert open_rows, "round two is on the queue and unjudged"

        first_seen: list[str] = []
        ejected: dict[str, str] = {}

        def _config_and_eject(entry):
            first_seen.append(entry.title)
            if len(first_seen) == 1:
                for row in open_rows:
                    payload = json.loads(row["trace_payload"])
                    if payload["card_a"]["title"] != entry.title:
                        resolve_pending([row], "discard-a")
                        ejected["title"] = payload["card_a"]["title"]
                        break
            return _per_item_config(entry)

        records = _dispatch(
            repo, backend="fixture", backend_config_for=_config_and_eject
        )
        assert ejected, "the mid-run discard was written"
        dropped = [r for r in records if r.title == ejected["title"]]
        assert [r.outcome for r in dropped] == [
            dispatch.OUTCOME_DISCARDED_SINCE_QUEUED
        ], "the queue snapshot is stale by the time the loop reaches it"
        assert dropped[0].branch_name == ""
        assert "discard-a" in dropped[0].detail
        assert not [b for b in _branches(repo) if b.endswith(dropped[0].key[:12])]
        assert ejected["title"] not in [
            r["item_id"] for r in dispatch.dispatched("dispatch-domain")
        ]


class TestImmutableSelectedEntries:
    @staticmethod
    def _entry(pool, item_id):
        item = pool.items[item_id]
        return dispatch.QueueEntry(
            key=dispatch.dispatch_key(item.content),
            item_id=item_id,
            rank=1,
            work_type="investigation",
            destination=dispatch.DEST_HUMAN_QUEUE,
            title="selected",
            standing=dispatch.TournamentStanding(
                points=3,
                played=2,
                rank=1,
                rounds=2,
                pool_id="selection-time-pool",
                pair_keys=["a" * 64],
            ),
            workorder_files=[],
            payload=item.payload,
        )

    def test_later_rank_drift_does_not_replace_a_selected_snapshot(self, monkeypatch):
        pool, (item_id,) = _pool([_payload("selected", "investigation")])
        entry = self._entry(pool, item_id)
        claimed = []

        monkeypatch.setattr(dispatch, "init", lambda: None)
        monkeypatch.setattr(dispatch, "_load", lambda *_args: (7, "domain", pool))
        monkeypatch.setattr(dispatch, "_require_repo_for", lambda *_args: None)

        def claim(_domain_id, candidate, **_kwargs):
            claimed.append(candidate)
            return dispatch.Claim(
                dispatch.OUTCOME_ALREADY_DISPATCHED,
                detail="selection already handled",
            )

        monkeypatch.setattr(dispatch, "_claim", claim)
        live = replace(
            entry,
            rank=9,
            standing=dispatch.TournamentStanding(
                points=entry.standing.points,
                played=entry.standing.played,
                rank=9,
                rounds=entry.standing.rounds,
                pool_id="reranked-live-pool",
                pair_keys=entry.standing.pair_keys,
            ),
        )
        monkeypatch.setattr(dispatch, "queue_from_pool", lambda *_args: [live])

        records = dispatch._dispatch_domain_unlocked("domain", selected_entries=[entry])

        assert claimed == [entry]
        assert records[0].outcome == dispatch.OUTCOME_ALREADY_DISPATCHED

    def test_changed_pool_content_refuses_before_a_claim(self, monkeypatch):
        pool, (item_id,) = _pool([_payload("selected", "investigation")])
        entry = self._entry(pool, item_id)
        pool.items[item_id] = swiss.item_from_payload(
            _payload("content changed", "investigation")
        )

        monkeypatch.setattr(dispatch, "init", lambda: None)
        monkeypatch.setattr(dispatch, "_load", lambda *_args: (7, "domain", pool))
        monkeypatch.setattr(
            dispatch,
            "_claim",
            lambda *_args, **_kwargs: pytest.fail("mismatched content was claimed"),
        )

        with pytest.raises(RuntimeError, match="immutable snapshot"):
            dispatch._dispatch_domain_unlocked("domain", selected_entries=[entry])


class TestReturnEdgeCloses:
    def test_a_branch_from_outside_the_tournament_has_no_standing(self, fabric, repo):
        from bin import fix_branches

        _git(repo, "checkout", "-b", "hand-written")
        (repo / "by-hand.txt").write_text("hand\n")
        _git(repo, "add", "by-hand.txt")
        _git(repo, "commit", "-m", "by hand")
        _git(repo, "checkout", "main")
        bid = fix_branches.register_branch(str(repo), "hand-written")

        assert dispatch.standing_for_branch(bid) is None

    def test_validation_records_ranking_evidence_for_a_dispatched_branch(
        self, fabric, tmp_path
    ):
        from bin import branch_validator

        record = _harness_dispatch(fabric, tmp_path)
        entry = {e.item_id: e for e in dispatch.queue("dispatch-domain")}[
            record.item_id
        ]

        def safe_test_runner(command, _cwd):
            return {
                "./red.sh": ("RED 1/1\n", 0),
                "./green.sh": ("GREEN 2/2\n", 0),
            }[command]

        result = branch_validator._validate_with_runner(
            record.fix_branch_id,
            red_cmd="./red.sh",
            green_cmd="./green.sh",
            scratch_dir=str(tmp_path / "scratch"),
            standing=dispatch.standing_for_branch(record.fix_branch_id),
            runner=safe_test_runner,
        )
        assert result["passed"] is True
        assert result["ranking_evidence_join"] == "joined", (
            "the standing the dispatcher recorded is the standing the "
            "validator keys the beat outcome to"
        )
        example = result["ranking_evidence"]
        assert example["pool_id"] == entry.standing.pool_id
        assert example["pair_keys"] == sorted(entry.standing.pair_keys)
        assert example["workorder_ref"] == entry.item_id
        assert [
            row["workorder_ref"]
            for row in branch_validator.evidence_for_pair(entry.standing.pair_keys[0])
        ] == [entry.item_id]

    def test_the_cli_can_refuse_the_return_edge_explicitly(
        self, fabric, tmp_path, capsys
    ):
        from bin import branch_validator

        record = _harness_dispatch(fabric, tmp_path)
        pool_id = dispatch.standing_for_branch(record.fix_branch_id)["pool_id"]
        with pytest.raises(SystemExit) as exc:
            _validate_cli(record, tmp_path, "--no-standing")
        assert exc.value.code == 2
        assert "host-shell validation is retired" in capsys.readouterr().err
        assert branch_validator.ranking_evidence_for_pool(pool_id) == []


class TestWorkorderRefNamesTheItem:
    def test_two_items_of_one_domain_do_not_share_a_lineage(self, fabric, repo):
        from bin import fix_branches

        _judged_pair(fabric)
        records = _dispatch(repo)
        refs = [
            fix_branches.get_branch(r.fix_branch_id)["workorder_ref"] for r in records
        ]
        assert refs == [r.item_id for r in records]
        assert len(set(refs)) == 2, (
            "the domain name is a per-domain constant: lineage stamped with "
            "it cannot say which ranked item a branch implements"
        )


class TestRunExitCode:
    def test_a_run_that_authored_nothing_and_failed_exits_nonzero(
        self, fabric, repo, tmp_path, capsys
    ):
        stub = _stub_script(tmp_path / "always-fails.sh", "exit 3\n")
        _judged_pair(fabric)
        assert _run_cli(repo, "command", {"argv": [str(stub)]}) == 1
        captured = capsys.readouterr()
        assert "nothing was authored" in captured.err
        assert json.loads(captured.out)[0]["outcome"] == "failed"

    def test_a_partial_failure_still_exits_zero(self, fabric, repo, tmp_path):
        stub = _stub_script(
            tmp_path / "picky.sh",
            (
                'if [ "$WORKORDER_TITLE" = "poison" ]; then exit 7; fi\n'
                "echo ok > authored.txt\n"
            ),
        )
        _domain([_payload("poison"), _payload("clean")])
        _judge(fabric, losers=("clean",))
        assert _run_cli(repo, "command", {"argv": [str(stub)]}) == 0

    def test_a_run_with_nothing_to_do_exits_zero(self, fabric, repo):
        _domain([_payload("a"), _payload("b")])
        assert _run_cli(repo, "fixture") == 0


def test_restart_readopts_exact_prepared_author_without_new_standing(
    fabric, repo, monkeypatch
):
    _judged_pair(fabric)
    real_record = branch_author._record_author_candidate

    def record_then_die(*args, **kwargs):
        real_record(*args, **kwargs)
        raise KeyboardInterrupt("worker died after durable candidate")

    monkeypatch.setattr(branch_author, "_record_author_candidate", record_then_die)
    with pytest.raises(KeyboardInterrupt, match="durable candidate"):
        _dispatch(repo, limit=1)

    claimed = dispatch.dispatched("dispatch-domain")
    assert len(claimed) == 1
    original = claimed[0]
    assert original["outcome"] == dispatch.OUTCOME_CLAIMED
    transition = branch_author.get_author_transition(str(repo), original["branch_name"])
    assert transition is not None and transition["candidate_head_sha"]
    assert transition["terminal_kind"] is None
    original_rank = original["standing_rank"]
    original_item = original["item_id"]
    original_dispatch_id = original["id"]

    monkeypatch.setattr(branch_author, "_record_author_candidate", real_record)
    recovered = _dispatch(repo, limit=1, recover_unresolved=True)
    assert len(recovered) == 1
    assert recovered[0].outcome == dispatch.OUTCOME_AUTHORED
    assert recovered[0].dispatch_id == original_dispatch_id
    assert recovered[0].item_id == original_item
    assert recovered[0].rank == original_rank
    rows = dispatch.dispatched("dispatch-domain")
    assert len(rows) == 1
    assert rows[0]["id"] == original_dispatch_id
    assert rows[0]["outcome"] == dispatch.OUTCOME_AUTHORED
    recovery_source = one(
        fabric,
        "SELECT source FROM work_dispatch_recovery WHERE dispatch_id=?",
        (original_dispatch_id,),
    )[0]
    assert recovery_source == "campaign-automation-worker"
