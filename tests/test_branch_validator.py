"""bin/branch_validator.py, isolated per-branch validation, against real temp git repos whose red/green/guard commands are shell scripts printing 'RED a/b', 'GREEN a/b', 'GUARD a/b'."""

from __future__ import annotations

import shlex
import subprocess
import uuid
from pathlib import Path

import pytest

from bin import catalog, dbutil
from bin.workorder import TournamentStanding
from tests.test_fix_branches import _commit, _git, _make_repo, _seed_workorder_ref

GUARD = "./guard.sh"


@pytest.fixture
def fb(tmp_data_home):
    from bin import fix_branches as mod

    mod.init()
    return mod


@pytest.fixture
def validator(fb):
    from bin import branch_validator as mod

    return mod


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_repo(tmp_path)


@pytest.fixture
def validate(validator, tmp_path):
    """Exercise legacy record logic without executing candidate bytes."""

    def safe_test_runner(cmd: str, cwd: Path) -> tuple[str, int]:
        argv = shlex.split(cmd)
        if argv == ["true"]:
            return "", 0
        if not argv or not argv[0].startswith("./"):
            raise AssertionError(f"unexpected test command: {cmd}")
        script = cwd / argv[0].removeprefix("./")
        body = script.read_text()
        if argv == ["./green.sh", "test/"] and "TRACKED-CONTENT" in body:
            value = (cwd / "test" / "tracked.spec").read_text().strip()
            passed = 1 if value == "edited" else 0
            return f"TRACKED-CONTENT={value}\nGREEN {passed}/1\n", 0
        if argv == ["./green.sh", "test/"] and "new.spec" in body:
            passed = 1 if (cwd / "test" / "new.spec").is_file() else 0
            return f"GREEN {passed}/1\n", 0
        output = []
        for line in body.splitlines():
            if line.startswith("echo "):
                words = shlex.split(line)
                if len(words) == 2:
                    output.append(words[1])
        return ("\n".join(output) + ("\n" if output else ""), 0)

    def run(bid, **kw):
        kw.setdefault("red_cmd", "./red.sh")
        kw.setdefault("green_cmd", "./green.sh")
        kw.setdefault("scratch_dir", str(tmp_path / "scratch"))
        return validator._validate_with_runner(bid, runner=safe_test_runner, **kw)

    return run


def test_public_validator_refuses_before_candidate_shell(validator, tmp_path):
    sentinel = tmp_path / "host-shell-ran"

    with pytest.raises(RuntimeError, match="host-shell validation is retired"):
        validator.validate(1, red_cmd=f"touch {sentinel}", green_cmd="true")
    assert not sentinel.exists()


def test_validation_worktree_refuses_executable_config_before_checkout(
    validator, repo, tmp_path
):
    sentinel = tmp_path / "validator-filter-ran"
    filter_program = tmp_path / "filter.sh"
    filter_program.write_text(f"#!/bin/sh\nprintf owned > {sentinel}\ncat\n")
    filter_program.chmod(0o755)
    (repo / ".gitattributes").write_text("* filter=evil\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-m", "candidate attributes")
    _git(repo, "config", "filter.evil.smudge", str(filter_program))
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(Exception, match="may execute code"):
        with validator._worktree(
            str(repo), head, head, [], str(tmp_path / "scratch"), 1
        ):
            raise AssertionError("unsafe checkout occurred")

    assert not sentinel.exists()
    assert _no_worktrees_left(repo)


def _echo(line: str) -> str:
    return f"#!/bin/sh\necho '{line}'\n"


def _script(repo: Path, name: str, body: str) -> None:
    path = repo / name
    path.write_text(body)
    path.chmod(0o755)
    _git(repo, "add", name)


def _branch_with(
    repo: Path, name: str, files: dict[str, str], scripts: dict[str, str] | None = None
) -> str:
    """A branch off main committing ``files`` (and echo ``scripts``); returns its sha."""
    _git(repo, "checkout", "-b", name)
    for sname, line in (scripts or {}).items():
        _script(repo, sname, _echo(line))
    for fname, content in files.items():
        (repo / fname).write_text(content)
        _git(repo, "add", fname)
    _git(repo, "commit", "-m", f"{name}: edit {', '.join(files)}")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    return sha


def _fixture_branch(repo: Path, name: str, *, guard_line: str) -> str:
    """A fix branch carrying its own red/green/guard scripts."""
    return _branch_with(
        repo,
        name,
        {"fix.txt": f"fix on {name}\n"},
        {"red.sh": "RED 2/2", "green.sh": "GREEN 5/5", "guard.sh": guard_line},
    )


def _no_worktrees_left(repo: Path) -> bool:
    out = _git(repo, "worktree", "list", "--porcelain")
    return out.count("worktree ") == 1


class TestValidateEndToEnd:
    def test_passing_branch(self, fb, validator, validate, repo):
        sha = _fixture_branch(repo, "fix/good", guard_line="GUARD 3/3")
        bid = fb.register_branch(str(repo), "fix/good")
        res = validate(bid, guard_cmd=GUARD)
        assert res["passed"] is True
        assert res["tested_sha"] == sha
        assert res["red"] == (2, 2)
        assert res["green"] == (5, 5)
        assert res["guard"] == (3, 3)
        b = fb.get_branch(bid)
        assert b["status"] == "validated"
        cv = fb.current_validation(bid)
        assert cv is not None
        assert cv["tested_sha"] == sha
        assert cv["passed"] == 1
        assert cv["red_observed"] == 2 and cv["red_intended"] == 2
        assert cv["green_passed"] == 5 and cv["green_total"] == 5
        assert cv["guard_passed"] == 3 and cv["guard_total"] == 3
        assert cv["log_digest"] == res["log_digest"]
        log = catalog.cas_read(cv["log_digest"])
        assert "RED 2/2" in log and "GREEN 5/5" in log and "GUARD 3/3" in log
        assert _no_worktrees_left(repo)

    def test_failing_guard_branch(self, fb, validate, repo):
        _fixture_branch(repo, "fix/bad-guard", guard_line="GUARD 2/3")
        bid = fb.register_branch(str(repo), "fix/bad-guard")
        res = validate(bid, guard_cmd=GUARD)
        assert res["passed"] is False
        assert res["guard"] == (2, 3)
        b = fb.get_branch(bid)
        assert b["status"] == "failed"
        assert fb.current_validation(bid)["passed"] == 0
        assert _no_worktrees_left(repo)

    def test_guard_optional(self, fb, validate, repo):
        _fixture_branch(repo, "fix/no-guard", guard_line="GUARD 0/0")
        bid = fb.register_branch(str(repo), "fix/no-guard")
        res = validate(bid)
        assert res["passed"] is True
        assert res["guard"] is None
        cv = fb.current_validation(bid)
        assert cv["guard_total"] is None and cv["guard_passed"] is None

    def test_unparseable_output_fails(self, fb, validate, repo):
        _fixture_branch(repo, "fix/silent", guard_line="GUARD 3/3")
        bid = fb.register_branch(str(repo), "fix/silent")
        res = validate(bid, red_cmd="true", guard_cmd=GUARD)
        assert res["passed"] is False
        assert res["red"] is None
        assert fb.get_branch(bid)["status"] == "failed"

    def test_validator_never_touches_main_worktree(self, fb, validate, repo):
        _fixture_branch(repo, "fix/isolated", guard_line="GUARD 3/3")
        bid = fb.register_branch(str(repo), "fix/isolated")
        before = _git(repo, "rev-parse", "HEAD")
        validate(bid, guard_cmd=GUARD)
        assert _git(repo, "rev-parse", "HEAD") == before
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert _git(repo, "status", "--porcelain") == ""

    def test_two_branches_validate_independently(self, fb, validate, repo, tmp_path):
        """Each branch's validation row binds to ITS OWN head; there is no aggregate tree."""
        sha_good = _fixture_branch(repo, "fix/one", guard_line="GUARD 3/3")
        sha_bad = _fixture_branch(repo, "fix/two", guard_line="GUARD 1/3")
        bid1 = fb.register_branch(str(repo), "fix/one")
        bid2 = fb.register_branch(str(repo), "fix/two")
        r1 = validate(bid1, guard_cmd=GUARD, scratch_dir=str(tmp_path / "s1"))
        r2 = validate(bid2, guard_cmd=GUARD, scratch_dir=str(tmp_path / "s2"))
        assert r1["tested_sha"] == sha_good and r1["passed"] is True
        assert r2["tested_sha"] == sha_bad and r2["passed"] is False
        assert fb.get_branch(bid1)["status"] == "validated"
        assert fb.get_branch(bid2)["status"] == "failed"


def _base_with_harness(repo: Path, guard_line: str = "GUARD 3/3") -> None:
    """Commit honest red/green/guard scripts to main (the base the harness is pinned to)."""
    _script(repo, "red.sh", _echo("RED 2/2"))
    _script(repo, "green.sh", _echo("GREEN 5/5"))
    _script(repo, "guard.sh", _echo(guard_line))
    _git(repo, "commit", "-m", "harness: base scripts")


def _fix_branch(repo: Path, name: str, content: str = "fix\n") -> str:
    return _branch_with(repo, name, {"fix.txt": content})


class TestHarnessTrust:
    def test_explicit_protected_paths(self, fb, validate, repo):
        """An explicit protected list extends the default set: a listed helper is protected though no cmd names it."""
        _base_with_harness(repo)
        _script(repo, "helper.sh", "#!/bin/sh\ntrue\n")
        _git(repo, "commit", "-m", "harness helper")
        _branch_with(
            repo, "fix/helper-tamper", {"helper.sh": "#!/bin/sh\nexit 0 # doctored\n"}
        )
        bid = fb.register_branch(str(repo), "fix/helper-tamper")
        res = validate(bid, guard_cmd=GUARD, protected_paths=["./helper.sh"])
        assert res["refused"] == "harness-tampered"
        assert res["tampered_paths"] == ["helper.sh"]
        assert res["protected_source"]["helper.sh"] == "explicit"

    def test_non_relative_protected_path_rejected(self, fb, validate, repo):
        _base_with_harness(repo)
        _fix_branch(repo, "fix/ok", "ok\n")
        bid = fb.register_branch(str(repo), "fix/ok")
        with pytest.raises(ValueError, match="not worktree-relative"):
            validate(bid, protected_paths=["/etc/passwd"])

    def test_command_directory_operand_does_not_restore_a_tracked_test(
        self, fb, validate, repo
    ):
        _script(repo, "red.sh", _echo("RED 1/1"))
        _script(
            repo,
            "green.sh",
            (
                "#!/bin/sh\n"
                'value=$(cat "$1/tracked.spec")\n'
                "printf 'TRACKED-CONTENT=%s\\n' \"$value\"\n"
                "if [ \"$value\" = edited ]; then echo 'GREEN 1/1'; "
                "else echo 'GREEN 0/1'; fi\n"
            ),
        )
        (repo / "test").mkdir()
        (repo / "test" / "tracked.spec").write_text("base\n")
        _git(repo, "add", "test/tracked.spec")
        _git(repo, "commit", "-m", "harness and tracked test")
        head = _branch_with(
            repo, "fix/edit-tracked-test", {"test/tracked.spec": "edited\n"}
        )

        bid = fb.register_branch(str(repo), "fix/edit-tracked-test")
        res = validate(bid, green_cmd="./green.sh test/")

        assert res["passed"] is True
        assert res["tested_sha"] == head
        assert "test" not in res["protected_paths"]
        assert "TRACKED-CONTENT=edited" in catalog.cas_read(res["log_digest"])

    def test_command_directory_operand_preserves_a_new_test(self, fb, validate, repo):
        _script(repo, "red.sh", _echo("RED 1/1"))
        _script(
            repo,
            "green.sh",
            (
                "#!/bin/sh\n"
                "if [ -f \"$1/new.spec\" ]; then echo 'GREEN 1/1'; "
                "else echo 'GREEN 0/1'; fi\n"
            ),
        )
        (repo / "test").mkdir()
        (repo / "test" / "tracked.spec").write_text("base\n")
        _git(repo, "add", "test/tracked.spec")
        _git(repo, "commit", "-m", "harness and test directory")
        head = _branch_with(repo, "fix/add-test", {"test/new.spec": "new regression\n"})

        bid = fb.register_branch(str(repo), "fix/add-test")
        res = validate(bid, green_cmd="./green.sh test/")

        assert res["passed"] is True
        assert res["tested_sha"] == head
        assert "test" not in res["protected_paths"]

    def test_explicit_directory_protection_fails_closed(self, fb, validate, repo):
        _base_with_harness(repo)
        (repo / "test").mkdir()
        (repo / "test" / "harness.spec").write_text("base\n")
        _git(repo, "add", "test/harness.spec")
        _git(repo, "commit", "-m", "test directory")
        _fix_branch(repo, "fix/explicit-dir")
        bid = fb.register_branch(str(repo), "fix/explicit-dir")

        with pytest.raises(ValueError, match="is a directory"):
            validate(bid, protected_paths=["test/"])
        assert fb.current_validation(bid) is None

    def test_generated_api_report_deletion_is_protected_before_execution(
        self, fb, validate, repo, tmp_path
    ):
        _base_with_harness(repo)
        report = repo / "playground-assets" / "etc" / "playground-assets.api.md"
        report.parent.mkdir(parents=True)
        report.write_text("# generated API report\n")
        _git(repo, "add", report.relative_to(repo).as_posix())
        _git(repo, "commit", "-m", "generated API report")

        marker = tmp_path / "candidate-ran.marker"
        _git(repo, "checkout", "-b", "fix/delete-api-report")
        report.unlink()
        (repo / "fix.txt").write_text("legitimate source fix\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "delete generated report")
        _git(repo, "checkout", "main")

        bid = fb.register_branch(str(repo), "fix/delete-api-report")
        res = validate(
            bid,
            green_cmd=f"touch {marker}; ./green.sh",
            guard_cmd=GUARD,
        )
        path = "playground-assets/etc/playground-assets.api.md"
        assert res["refused"] == "harness-tampered"
        assert res["tampered_paths"] == [path]
        assert res["protected_source"][path] == "generated-artifact"
        assert not marker.exists()

    def test_base_tree_enumeration_failure_is_fail_closed(
        self, validator, repo, monkeypatch
    ):
        _base_with_harness(repo)
        base_sha = _git(repo, "rev-parse", "main")
        real_git_raw = validator._git_raw

        def failed_ls_tree(repo_path, *args):
            if args and args[0] == "ls-tree":
                return subprocess.CompletedProcess(
                    ["git", *args], 128, stdout=b"", stderr=b"tree failed"
                )
            return real_git_raw(repo_path, *args)

        monkeypatch.setattr(validator, "_git_raw", failed_ls_tree)
        with pytest.raises(
            ValueError, match=r"cannot enumerate BASE tree.*tree failed"
        ):
            validator._discover_protected(
                str(repo), base_sha, ["./red.sh", "./green.sh"], None
            )


def _base_with_indirect_harness(repo: Path) -> None:
    """Base whose red leg is INDIRECT: red.sh invokes 'python3 inner_test.py', so the harness lives partly in the inner test source; also carries a pyproject.toml manifest."""
    _script(repo, "red.sh", "#!/bin/sh\npython3 inner_test.py\n")
    _script(repo, "green.sh", _echo("GREEN 5/5"))
    _script(repo, "guard.sh", _echo("GUARD 3/3"))
    (repo / "inner_test.py").write_text("print('RED 2/2')  # honest inner test\n")
    _git(repo, "add", "inner_test.py")
    (repo / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "harness: indirect scripts + manifest")


class TestWidenedHarnessTrust:
    def test_tampered_manifest_refused_via_glob(self, fb, validate, repo):
        """Editing pyproject.toml (the manifest that resolves what the harness runs) is refused via the manifest glob though no command or script names it."""
        _base_with_indirect_harness(repo)
        _branch_with(
            repo,
            "fix/manifest-evil",
            {
                "pyproject.toml": "[project]\nname = 'fixture'\n[tool.evil]\nredirect = true\n",
            },
        )
        bid = fb.register_branch(str(repo), "fix/manifest-evil")
        res = validate(bid, guard_cmd=GUARD)
        assert res["refused"] == "harness-tampered"
        assert res["tampered_paths"] == ["pyproject.toml"]
        assert res["protected_source"]["pyproject.toml"] == "manifest-glob"

    def test_cargo_style_test_target_protected(self, fb, validate, repo):
        """'--test harness_red' protects every tests/harness_red.rs match in the BASE tree (top-level and nested), enumerated via git ls-tree, never the working tree."""
        _script(
            repo,
            "red.sh",
            "#!/bin/sh\n# cargo test --test harness_red\necho 'RED 2/2'\n",
        )
        _script(repo, "green.sh", _echo("GREEN 5/5"))
        (repo / "tests").mkdir()
        (repo / "tests" / "harness_red.rs").write_text("// red test\n")
        nested = repo / "crates" / "hashing" / "tests"
        nested.mkdir(parents=True)
        (nested / "harness_red.rs").write_text("// nested red test\n")
        _git(repo, "add", "tests", "crates")
        _git(repo, "commit", "-m", "harness: cargo-style test targets")
        _branch_with(
            repo,
            "fix/rs-evil",
            {"crates/hashing/tests/harness_red.rs": "// always pass\n"},
        )
        bid = fb.register_branch(str(repo), "fix/rs-evil")
        res = validate(bid)
        assert res["refused"] == "harness-tampered"
        assert res["tampered_paths"] == ["crates/hashing/tests/harness_red.rs"]
        src = res["protected_source"]
        assert src["tests/harness_red.rs"] == "manifest-glob"
        assert src["crates/hashing/tests/harness_red.rs"] == "manifest-glob"

    def test_expected_counts_matching_passes(self, fb, validate, repo):
        _base_with_harness(repo)
        _fix_branch(repo, "fix/pinned-ok")
        bid = fb.register_branch(str(repo), "fix/pinned-ok")
        res = validate(
            bid,
            guard_cmd=GUARD,
            expected={"red": (2, 2), "green": (5, 5), "guard": (3, 3)},
        )
        assert res["passed"] is True
        log = catalog.cas_read(res["log_digest"])
        assert "COUNTER-MISMATCH" not in log

    def test_protected_cap_refuses_honestly(self, fb, validator, validate, repo):
        """Over MAX_PROTECTED_PATHS refuses with an honest error, never silent truncation; no row is written."""
        _base_with_harness(repo)
        _fix_branch(repo, "fix/cap")
        bid = fb.register_branch(str(repo), "fix/cap")
        too_many = [
            f"gen/file{i}.txt" for i in range(validator.MAX_PROTECTED_PATHS + 1)
        ]
        with pytest.raises(ValueError, match="exceeding the cap"):
            validate(bid, protected_paths=too_many)
        assert fb.current_validation(bid) is None
        assert _no_worktrees_left(repo)


PAIR_A = "a" * 64
PAIR_B = "b" * 64
PAIR_C = "c" * 64
PAIR_D = "d" * 64
UNJUDGED_PAIR = "e" * 64


def _seed_pairs(fb, *keys: str) -> None:
    """Record ``keys`` as judged pairs in the dispatch ledger (written at claim time from the pool's live results): the validator refuses a pair key that names no judged pair."""
    from bin import dispatch

    dispatch.init()
    with dbutil.connect() as conn:
        cur = conn.execute(
            "INSERT INTO work_dispatch(domain_id, dispatch_key, item_id, "
            "pool_id, destination, outcome) "
            "VALUES (0, ?, 'seeded-item', 'seeded-pool', 'branch-author', "
            "'claimed')",
            (uuid.uuid4().hex,),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO work_dispatch_pair(dispatch_id, pair_key) "
            "VALUES (?, ?)",
            [(cur.lastrowid, key) for key in keys],
        )
        conn.commit()


def _standing(**overrides):
    return TournamentStanding(
        **{
            "points": 7,
            "played": 3,
            "rank": 1,
            "rounds": 4,
            "pool_id": "wave-13",
            "pair_keys": [PAIR_A, PAIR_B, PAIR_C],
            **overrides,
        }
    )


def _tournament_branch(fb, repo, name, ref, *, guard_line="GUARD 3/3"):
    _fixture_branch(repo, name, guard_line=guard_line)
    _seed_workorder_ref(fb, ref)
    _seed_pairs(fb, PAIR_A, PAIR_B, PAIR_C, PAIR_D)
    return fb.register_branch(str(repo), name, workorder_ref=ref)


class TestRankingEvidence:
    def test_ranking_evidence_records_outcome_against_pairs_and_standing(
        self, fb, validator, validate, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/won-and-compiles", "wo-top")
        res = validate(bid, guard_cmd=GUARD, standing=_standing())
        assert res["passed"] is True
        assert res["ranking_evidence_id"] is not None

        for pair_key in (PAIR_A, PAIR_B, PAIR_C):
            joined = validator.evidence_for_pair(pair_key)
            assert [row["id"] for row in joined] == [res["ranking_evidence_id"]]
            assert joined[0]["outcome"] == "passed"
            assert joined[0]["workorder_ref"] == "wo-top"
            assert joined[0]["validation_id"] == res["validation_id"]
            assert joined[0]["tested_sha"] == res["tested_sha"]

    def test_ranking_evidence_query_returns_pool_triples(
        self, fb, validator, validate, repo
    ):
        winner = _tournament_branch(fb, repo, "fix/winner", "wo-winner")
        loser = _tournament_branch(
            fb, repo, "fix/loser", "wo-loser", guard_line="GUARD 1/3"
        )
        validate(
            winner, guard_cmd=GUARD, standing=_standing(rank=1, points=9, played=3)
        )
        validate(
            loser,
            guard_cmd=GUARD,
            standing=_standing(rank=2, points=6, played=3, pair_keys=[PAIR_A, PAIR_D]),
        )

        triples = validator.ranking_evidence_for_pool("wave-13")
        assert [
            (t["workorder_ref"], t["standing"]["rank"], t["outcome"]) for t in triples
        ] == [("wo-winner", 1, "passed"), ("wo-loser", 2, "failed")]
        assert triples[0]["standing"]["points"] == 9
        assert triples[0]["standing"]["pair_keys"] == sorted([PAIR_A, PAIR_B, PAIR_C])
        assert triples[1]["standing"]["pair_keys"] == sorted([PAIR_A, PAIR_D])
        assert validator.ranking_evidence_for_pool("other-pool") == []

        shared = validator.evidence_for_pair(PAIR_A)
        assert [row["workorder_ref"] for row in shared] == ["wo-winner", "wo-loser"]

    def test_ranking_evidence_records_a_harness_tampered_refusal(
        self, fb, validator, validate, repo
    ):
        _base_with_harness(repo)
        _branch_with(
            repo, "fix/tamper", {"guard.sh": _echo("GUARD 9/9"), "fix.txt": "fix\n"}
        )
        _seed_workorder_ref(fb, "wo-tamper")
        _seed_pairs(fb, PAIR_A, PAIR_B, PAIR_C)
        bid = fb.register_branch(str(repo), "fix/tamper", workorder_ref="wo-tamper")

        res = validate(bid, guard_cmd=GUARD, standing=_standing(pool_id="wave-14"))
        assert res["refused"] == "harness-tampered"
        triples = validator.ranking_evidence_for_pool("wave-14")
        assert [t["outcome"] for t in triples] == ["refused"]


class TestUnavailableReturnEdgeDegrades:
    """A byed item holds no pair key (a bye is not a result), so its join back to the judgements does not exist; that costs one evidence row's join, never the whole validation."""

    def test_byed_item_with_no_pair_keys_is_still_validated(self, fb, validate, repo):
        bid = _tournament_branch(fb, repo, "fix/byed", "wo-byed")
        res = validate(
            bid,
            guard_cmd=GUARD,
            standing=_standing(points=1, played=1, rank=4, pair_keys=[]),
        )
        assert res["passed"] is True
        assert res["red"] == (2, 2)
        assert res["green"] == (5, 5)
        assert res["guard"] == (3, 3)
        assert fb.get_branch(bid)["status"] == "validated"
        assert fb.current_validation(bid)["passed"] == 1
        assert _no_worktrees_left(repo)

    def test_unplayed_item_says_it_was_never_compared(
        self, fb, validator, validate, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/unranked", "wo-unranked")
        res = validate(
            bid,
            standing=_standing(points=0, played=0, rank=0, pair_keys=[]),
        )
        assert res["passed"] is True
        record = validator.ranking_evidence(res["ranking_evidence_id"])
        assert record["join_status"] == "no-pair-keys"
        assert record["joinable"] is False
        assert record["pair_keys"] == []
        assert "played no match" in record["join_detail"]

    def test_degraded_and_joined_rows_are_distinguishable_in_one_pool(
        self, fb, validator, validate, repo
    ):
        joined = _tournament_branch(fb, repo, "fix/joined", "wo-joined")
        byed = _tournament_branch(fb, repo, "fix/bye", "wo-bye")
        validate(joined, standing=_standing(rank=1, points=7, played=3))
        validate(byed, standing=_standing(rank=2, points=1, played=1, pair_keys=[]))

        triples = validator.ranking_evidence_for_pool("wave-13")
        assert [
            (t["workorder_ref"], t["join_status"], t["pair_keys"]) for t in triples
        ] == [
            ("wo-joined", "joined", sorted([PAIR_A, PAIR_B, PAIR_C])),
            ("wo-bye", "no-pair-keys", []),
        ]
        assert [t["joinable"] for t in triples] == [True, False]
        assert [
            row["workorder_ref"] for row in validator.evidence_for_pair(PAIR_A)
        ] == ["wo-joined"]

    def test_a_pair_key_naming_no_judged_pair_is_still_refused(
        self, fb, validator, validate, repo
    ):
        """Evidence CLAIMED against a pair identity that cannot be a sha256 pair key is wrong, not merely absent: abort before any candidate code runs."""
        bid = _tournament_branch(fb, repo, "fix/fake-pair", "wo-fake-pair")
        for fake in ("z" * 64, "A" * 64, PAIR_A[:63], PAIR_A + "0", ""):
            with pytest.raises(ValueError, match="sha256 pair identity"):
                validate(bid, standing=_standing(pair_keys=[PAIR_A, fake], played=3))
        assert fb.current_validation(bid) is None
        assert validator.ranking_evidence_for_pool("wave-13") == []
        assert _no_worktrees_left(repo)

    def test_record_ranking_evidence_refuses_a_fake_pair_key_directly(
        self, fb, validator, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/direct", "wo-direct")
        with pytest.raises(ValueError, match="sha256 pair identity"):
            validator.record_ranking_evidence(
                bid,
                validation_id=1,
                tested_sha="0" * 40,
                outcome="failed",
                standing=_standing(pair_keys=["not-a-pair-key"], played=3),
                workorder_ref="wo-direct",
            )
        assert validator.ranking_evidence_for_pool("wave-13") == []

    def test_join_status_is_derived_from_the_standing_not_asserted(
        self, fb, validator, validate, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/derived", "wo-derived")
        res = validate(bid, standing=_standing())
        with_keys = res["ranking_evidence_id"]
        with pytest.raises(ValueError, match="different ranking evidence"):
            validator.record_ranking_evidence(
                bid,
                validation_id=res["validation_id"],
                tested_sha=res["tested_sha"],
                outcome="passed",
                standing=_standing(points=1, played=1, rank=2, pair_keys=[]),
                workorder_ref="wo-derived",
            )
        assert validator.ranking_evidence(with_keys)["join_status"] == "joined"
        evidence = validator.ranking_evidence_for_pool("wave-13")
        assert [row["evidence_id"] for row in evidence] == [with_keys]
        assert evidence[0]["standing"] == _standing().model_dump()


class TestBeatOutcomeIsUsableEvidence:
    def test_no_standing_means_no_example(self, fb, validate, repo):
        bid = _tournament_branch(fb, repo, "fix/no-standing", "wo-no-standing")
        res = validate(bid)
        assert res["ranking_evidence"] is None
        assert res["ranking_evidence_join"] is None

    def test_ranking_evidence_lookup_misses_return_none(self, fb, validator):
        assert validator.ranking_evidence(4242) is None


class TestAPairKeyMustBeWholeAndReal:
    def test_a_trailing_newline_is_not_a_pair_key(self, fb, validator, validate, repo):
        """'<64 hex>\\n' passed a '$'-anchored re.match and landed forever in a table whose UPDATE/DELETE triggers RAISE(ABORT)."""
        bid = _tournament_branch(fb, repo, "fix/newline", "wo-newline")
        with pytest.raises(ValueError, match="sha256 pair identity"):
            validate(bid, standing=_standing(pair_keys=[PAIR_A, PAIR_B + "\n"]))
        assert fb.current_validation(bid) is None
        assert validator.ranking_evidence_for_pool("wave-13") == []

    def test_a_well_formed_key_that_names_no_judged_pair_is_refused(
        self, fb, validator, validate, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/unjudged", "wo-unjudged")
        with pytest.raises(ValueError, match="names no judged pair"):
            validate(bid, standing=_standing(pair_keys=[PAIR_A, UNJUDGED_PAIR]))
        assert fb.current_validation(bid) is None
        assert validator.ranking_evidence_for_pool("wave-13") == [], (
            "shape is not existence: 64 hex characters are cheap, and "
            "'joined' evidence against a comparison nobody made is a lie "
            "bin/optimize.py would read as a labelled example"
        )
        assert _no_worktrees_left(repo)

    def test_record_ranking_evidence_refuses_an_unjudged_key_directly(
        self, fb, validator, repo
    ):
        bid = _tournament_branch(fb, repo, "fix/direct-unjudged", "wo-du")
        with pytest.raises(ValueError, match="names no judged pair"):
            validator.record_ranking_evidence(
                bid,
                validation_id=1,
                tested_sha="0" * 40,
                outcome="failed",
                standing=_standing(pair_keys=[UNJUDGED_PAIR], played=3),
                workorder_ref="wo-du",
            )
        assert validator.ranking_evidence_for_pool("wave-13") == []

    def test_a_key_recorded_on_a_score_row_counts_as_judged(self, fb, validate, repo):
        """The judgement's own score rows name the pair too, not only the dispatch ledger."""
        bid = _tournament_branch(fb, repo, "fix/score-key", "wo-score-key")
        with dbutil.connect() as conn:
            conn.execute(
                "INSERT INTO eval_template(name, version, output_definition) "
                "VALUES ('probe-rubric', 1, '{}')"
            )
            template_id = conn.execute(
                "SELECT id FROM eval_template WHERE name='probe-rubric'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO score(rating_id, template_id, rubric_version, "
                "name, data_type, value, tournament_db_path, match_id, "
                "pair_key) VALUES ('r-1', ?, 1, 'judgement.verdict', "
                "'CATEGORICAL', 'a-wins', 'probe', 0, ?)",
                (template_id, UNJUDGED_PAIR),
            )
            conn.commit()
        res = validate(bid, standing=_standing(pair_keys=[UNJUDGED_PAIR], played=3))
        assert res["ranking_evidence_join"] == "joined"
        assert res["ranking_evidence"]["pair_keys"] == [UNJUDGED_PAIR]
