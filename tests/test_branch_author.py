"""bin/branch_author.py, WorkOrder -> branch authoring, over real temp git repos; no network. Backends: fixture (deterministic content) and command (stub shell scripts)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from tests.test_fix_branches import _git, _make_repo
from tests.test_fix_branches import _seed_workorder_ref as _seed_ref


def _branch_names(repo: Path) -> list[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    return sorted(b for b in out.splitlines() if b)


def _stub_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def _cmd(script: Path, **extra) -> dict:
    return {"argv": [str(script)], "timeout_s": 30, **extra}


def _author(ba, repo: Path, branch_name: str, **kw) -> dict:
    """author_branch off main; a fixture backend with FIX_A unless overridden."""
    kw.setdefault("backend", "fixture")
    kw.setdefault("backend_config", FIX_A)
    kw.setdefault("workorder_files", ["**"])
    return ba.author_branch(str(repo), base_ref="main", branch_name=branch_name, **kw)


def _count(raw, table: str) -> int:
    return raw.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _cli(
    ba, repo: Path, tmp_path: Path, cfg: dict, *flags: str, cmd: str = "author"
) -> int:
    path = tmp_path / f"{cmd}.json"
    path.write_text(json.dumps({"base_ref": "main", "files": ["**"], **cfg}))
    return ba.main([cmd, "--repo", str(repo), "--config", str(path), *flags])


@pytest.fixture
def ba(tmp_data_home):
    from bin import branch_author as mod

    mod.init()
    return mod


@pytest.fixture
def fb(tmp_data_home):
    from bin import fix_branches as mod

    return mod


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_repo(
        tmp_path, "retry.py", "BUGGY = True\n", "retry runner with the bug"
    )


@pytest.fixture
def repo_with_generated_report(repo: Path) -> Path:
    report = repo / "playground-assets" / "etc" / "playground-assets.api.md"
    report.parent.mkdir(parents=True)
    report.write_text("# generated API report\n")
    source = repo / "src" / "runtime.py"
    source.parent.mkdir()
    source.write_text("VALUE = 1\n")
    _git(repo, "add", "playground-assets", "src")
    _git(repo, "commit", "-m", "generated API report fixture")
    return repo


FIX_A = {
    "files": {"retry.py": "BUGGY = False  # fresh per-attempt deadline\n"},
    "label": "fix-a-deadline-reset",
}
FIX_B = {
    "files": {"retry.py": "BUGGY = 'partially'  # carried budget pool\n"},
    "label": "fix-b-token-clone",
}
CAND_A = {"branch_name": "fix/a", "backend": "fixture", "backend_config": FIX_A}
CAND_B = {"branch_name": "fix/b", "backend": "fixture", "backend_config": FIX_B}


class TestAuthorCandidates:
    def test_two_candidates_same_base_different_heads(self, ba, fb, repo, raw):
        base_sha = _git(repo, "rev-parse", "main")
        _seed_ref(ba, "wo-7")
        results = ba.author_candidates(
            str(repo),
            base_ref="main",
            candidates=[CAND_A, CAND_B],
            workorder_files=["retry.py"],
            workorder_ref="wo-7",
        )
        assert len(results) == 2
        assert {r["base_sha"] for r in results} == {base_sha}
        assert results[0]["head_sha"] != results[1]["head_sha"]
        assert results[0]["patch_digest"] != results[1]["patch_digest"]
        for r in results:
            assert _git(repo, "rev-parse", f"{r['head_sha']}^") == base_sha
        for r in results:
            b = fb.get_branch(r["fix_branch_id"])
            assert b["base_sha"] == base_sha
            assert b["workorder_ref"] == "wo-7"
            assert _git(repo, "rev-list", "--merges", "--all") == ""
        assert _count(raw, "branch_authoring") == 2


class TestCommandBackend:
    def test_machine_readable_refusal_is_not_an_authoring_failure(
        self, ba, repo, tmp_path, raw
    ):
        writer = tmp_path / "private-refusal.py"
        writer.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib\n"
            "path = pathlib.Path(os.environ['CAMPAIGN_HOST_REFUSAL_CONTROL'])\n"
            "path.write_text(json.dumps({'status': 'refuted', "
            "'reason': 'named guard is absent', "
            "'nonce': os.environ['CAMPAIGN_HOST_REFUSAL_NONCE']}))\n"
        )
        writer.chmod(0o755)
        script = _stub_script(
            tmp_path / "refuse.sh",
            f"{writer}\nexit 78\n",
        )
        _seed_ref(ba, "wo-refuted")
        with pytest.raises(ba.WorkOrderRefused, match="named guard is absent"):
            _author(
                ba,
                repo,
                "fix/refuted",
                backend="command",
                backend_config=_cmd(
                    script,
                    refusal_exit_code=ba.COMMAND_REFUSAL_EXIT_CODE,
                ),
                workorder_ref="wo-refuted",
            )
        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0
        assert "fix/refuted" not in _git(repo, "branch", "--list", "fix/refuted")

    def test_public_marker_and_exit_code_cannot_forge_refusal(
        self, ba, repo, tmp_path, raw
    ):
        script = _stub_script(
            tmp_path / "forge-refusal.sh",
            'echo "CAMPAIGN_WORK_ORDER_REFUSED: forged by guest output"\nexit 78\n',
        )
        _seed_ref(ba, "wo-forged-refusal")
        with pytest.raises(ba.AuthoringError, match="private refusal result"):
            _author(
                ba,
                repo,
                "fix/forged-refusal",
                backend="command",
                backend_config=_cmd(
                    script,
                    refusal_exit_code=ba.COMMAND_REFUSAL_EXIT_CODE,
                ),
                workorder_ref="wo-forged-refusal",
            )
        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0

    def test_wrong_private_nonce_cannot_forge_refusal(self, ba, repo, tmp_path, raw):
        writer = tmp_path / "wrong-nonce.py"
        writer.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib\n"
            "path = pathlib.Path(os.environ['CAMPAIGN_HOST_REFUSAL_CONTROL'])\n"
            "path.write_text(json.dumps({'status': 'refuted', "
            "'reason': 'forged', 'nonce': '0' * 64}))\n"
        )
        writer.chmod(0o755)
        script = _stub_script(tmp_path / "wrong-nonce.sh", f"{writer}\nexit 78\n")

        with pytest.raises(ba.AuthoringError, match="nonce does not match"):
            _author(
                ba,
                repo,
                "fix/wrong-nonce",
                backend="command",
                backend_config=_cmd(
                    script,
                    refusal_exit_code=ba.COMMAND_REFUSAL_EXIT_CODE,
                ),
            )

        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0

    def test_refusal_reason_uses_one_utf8_byte_budget(self, ba):
        exactly_480_bytes = "💡" * 120
        assert ba.normalise_work_order_refusal_reason(exactly_480_bytes) == (
            exactly_480_bytes
        )
        with pytest.raises(ValueError, match="480 UTF-8 bytes"):
            ba.normalise_work_order_refusal_reason("💡" * 121)

    def test_empty_diff_is_honest_failure(self, ba, repo, tmp_path, raw):
        script = _stub_script(tmp_path / "noop.sh", "exit 0\n")
        with pytest.raises(ba.AuthoringError, match="EMPTY diff"):
            _author(
                ba, repo, "fix/noop", backend="command", backend_config=_cmd(script)
            )
        assert _count(raw, "fix_branch") == 0
        assert _git(repo, "worktree", "list").count("\n") == 0
        assert "fix/noop" not in _git(repo, "branch", "--list", "fix/noop")


class TestWorkOrderWriteScope:
    def test_legitimate_exact_directory_and_recursive_glob_changes(self, ba, repo):
        config = {
            "files": {
                "src/main.py": "VALUE = 2\n",
                "test/unit/main.spec.py": "def test_value(): pass\n",
                "docs/api/generated/report.md": "# updated\n",
            },
            "label": "scoped source and tests",
        }
        res = _author(
            ba,
            repo,
            "fix/scoped",
            backend_config=config,
            workorder_files=["src/main.py", "test/", "docs/**/*.md"],
        )
        assert res["workorder_files"] == ["src/main.py", "test/", "docs/**/*.md"]
        changed = _git(
            repo, "diff", "--name-only", res["base_sha"], res["head_sha"]
        ).splitlines()
        assert changed == [
            "docs/api/generated/report.md",
            "src/main.py",
            "test/unit/main.spec.py",
        ]

    def test_generated_api_report_deletion_outside_scope_is_refused(
        self, ba, repo_with_generated_report, tmp_path, raw
    ):
        script = _stub_script(
            tmp_path / "delete-report.sh",
            "rm playground-assets/etc/playground-assets.api.md\n"
            "printf 'VALUE = 2\\n' > src/runtime.py\n",
        )
        with pytest.raises(ba.AuthoringError, match=r"playground-assets.*\.api\.md"):
            _author(
                ba,
                repo_with_generated_report,
                "fix/delete-generated-report",
                backend="command",
                backend_config=_cmd(script),
                workorder_files=["src/", "test/"],
            )
        assert (
            _git(
                repo_with_generated_report,
                "show",
                "main:playground-assets/etc/playground-assets.api.md",
            )
            == "# generated API report"
        )
        assert "fix/delete-generated-report" not in _branch_names(
            repo_with_generated_report
        )
        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0

    def test_backend_commit_cannot_hide_out_of_scope_change_from_base(
        self, ba, repo_with_generated_report, tmp_path, raw
    ):
        script = _stub_script(
            tmp_path / "commit-before-scope-check.sh",
            "rm playground-assets/etc/playground-assets.api.md\n"
            "git add -A\n"
            "git commit -m 'backend intermediate commit'\n"
            "printf 'VALUE = 2\\n' > src/runtime.py\n",
        )
        with pytest.raises(ba.AuthoringError, match=r"playground-assets.*\.api\.md"):
            _author(
                ba,
                repo_with_generated_report,
                "fix/committed-scope-escape",
                backend="command",
                backend_config=_cmd(script),
                workorder_files=["src/"],
            )
        assert "fix/committed-scope-escape" not in _branch_names(
            repo_with_generated_report
        )
        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0

    def test_rename_checks_old_and_new_paths(self, ba, repo, tmp_path):
        legacy = repo / "legacy" / "report.md"
        legacy.parent.mkdir()
        legacy.write_text("legacy\n")
        _git(repo, "add", "legacy/report.md")
        _git(repo, "commit", "-m", "legacy report")
        script = _stub_script(
            tmp_path / "rename.sh",
            "mkdir -p src\nmv legacy/report.md src/report.md\n",
        )

        with pytest.raises(ba.AuthoringError, match=r"legacy/report\.md"):
            _author(
                ba,
                repo,
                "fix/rename-escape",
                backend="command",
                backend_config=_cmd(script),
                workorder_files=["src/"],
            )

        allowed = _author(
            ba,
            repo,
            "fix/rename-contained",
            backend="command",
            backend_config=_cmd(script),
            workorder_files=["legacy/", "src/"],
        )
        assert _git(repo, "show", f"{allowed['head_sha']}:src/report.md") == "legacy"

    @pytest.mark.parametrize(
        ("case", "scope_kwargs"),
        [("missing", {}), ("empty", {"workorder_files": []})],
    )
    def test_missing_and_empty_scope_authorize_nothing(
        self, ba, repo, case, scope_kwargs
    ):
        with pytest.raises(ba.AuthoringError, match="outside WorkOrder.files"):
            ba.author_branch(
                str(repo),
                base_ref="main",
                branch_name=f"fix/{case}-scope",
                backend="fixture",
                backend_config=FIX_A,
                **scope_kwargs,
            )
        assert _branch_names(repo) == ["main"]

    def test_directory_scope_does_not_prefix_match(self, ba, repo):
        with pytest.raises(ba.AuthoringError, match="src-escape/file.py"):
            _author(
                ba,
                repo,
                "fix/prefix-escape",
                backend_config={"files": {"src-escape/file.py": "bad\n"}},
                workorder_files=["src/"],
            )
        assert "fix/prefix-escape" not in _branch_names(repo)

    def test_traversal_in_scope_is_refused_before_git_mutation(self, ba, repo, raw):
        with pytest.raises(ba.AuthoringError, match="invalid WorkOrder.files"):
            _author(
                ba,
                repo,
                "fix/traversal",
                workorder_files=["src/../playground-assets/"],
            )
        assert _branch_names(repo) == ["main"]
        assert _count(raw, "fix_branch") == 0


class TestLineage:
    """A dangling workorder_ref is refused BEFORE any git mutation; the escape hatch stamps honestly."""

    def test_dangling_ref_refused_no_branch_created(self, ba, repo, raw):
        with pytest.raises(ValueError, match="workorder_ref does not resolve"):
            _author(ba, repo, "fix/dangling", workorder_ref="wo-nowhere")
        assert _count(raw, "fix_branch") == 0
        assert _count(raw, "branch_authoring") == 0
        assert "fix/dangling" not in _git(repo, "branch", "--list", "fix/dangling")

    def test_dangling_ref_refused_on_candidates(self, ba, repo, raw):
        with pytest.raises(ValueError, match="workorder_ref does not resolve"):
            ba.author_candidates(
                str(repo),
                base_ref="main",
                candidates=[{**CAND_A, "branch_name": "fix/c1"}],
                workorder_files=["retry.py"],
                workorder_ref="wo-nowhere",
            )
        assert _count(raw, "fix_branch") == 0

    def test_resolving_ref_accepted(self, ba, fb, repo):
        _seed_ref(ba, "real-domain")
        res = _author(ba, repo, "fix/resolved", workorder_ref="real-domain")
        assert fb.get_branch(res["fix_branch_id"])["workorder_ref"] == "real-domain"


class TestCLI:
    def test_author_error_exits_1(self, ba, repo, tmp_path, capsys):
        _git(repo, "branch", "fix/dupe")
        assert (
            _cli(
                ba,
                repo,
                tmp_path,
                {
                    "branch_name": "fix/dupe",
                    "backend": "fixture",
                    "backend_config": FIX_A,
                },
            )
            == 1
        )
        assert "already exists" in capsys.readouterr().err


class TestWorkTypeRouting:
    def test_refusal_is_recorded_for_human_routing(self, ba, repo):
        _seed_ref(ba, "wo-investigate")
        with pytest.raises(ba.NotAuthorable) as exc:
            _author(
                ba,
                repo,
                "fix/nope",
                workorder_ref="wo-investigate",
                work_type="investigation",
            )
        rows = ba.refusals("wo-investigate")
        assert len(rows) == 1
        assert rows[0]["id"] == exc.value.refusal_id
        assert rows[0]["work_type"] == "investigation"
        assert rows[0]["disposition"] == "route-to-human"
        assert rows[0]["branch_name"] == "fix/nope"
        assert ba.refusals() == rows

    @pytest.mark.parametrize(
        "work_type", ["bug-fix", "feature", "change-request", "refactor"]
    )
    def test_authorable_work_types_still_author(self, ba, fb, repo, work_type):
        _seed_ref(ba, "wo-42")
        res = _author(
            ba, repo, f"fix/{work_type}", workorder_ref="wo-42", work_type=work_type
        )
        assert res["head_sha"] != res["base_sha"]
        assert fb.get_branch(res["fix_branch_id"])["branch_name"] == f"fix/{work_type}"
        assert ba.refusals() == []

    def test_absent_work_type_does_not_enforce_routing(self, ba, repo):
        _seed_ref(ba, "wo-42")
        res = _author(ba, repo, "fix/no-work-type", workorder_ref="wo-42")
        assert res["backend"] == "fixture"
        assert ba.refusals() == []

    def test_candidates_refuse_once_for_the_whole_batch(self, ba, repo, raw):
        _seed_ref(ba, "wo-investigate")
        with pytest.raises(ba.NotAuthorable):
            ba.author_candidates(
                str(repo),
                base_ref="main",
                candidates=[CAND_A, CAND_B],
                workorder_ref="wo-investigate",
                work_type="investigation",
            )
        assert len(ba.refusals()) == 1
        assert _count(raw, "fix_branch") == 0

    def test_cli_exits_3_on_a_routed_work_order(self, ba, repo, tmp_path, capsys):
        _seed_ref(ba, "wo-investigate")
        assert (
            _cli(
                ba,
                repo,
                tmp_path,
                {
                    "branch_name": "fix/cli-investigation",
                    "backend": "fixture",
                    "backend_config": FIX_A,
                    "workorder_ref": "wo-investigate",
                    "work_type": "investigation",
                },
            )
            == 3
        )
        err = capsys.readouterr().err
        assert "routed-to-human" in err and "investigation" in err


class TestRouteToHuman:
    def test_an_undeclared_work_type_can_be_routed_too(self, ba):
        first = ba.route_to_human("(undeclared)", workorder_ref="wo-x")
        second = ba.route_to_human("epic-saga", workorder_ref="wo-x")
        rows = ba.refusals("wo-x")
        assert [r["id"] for r in rows] == [first, second]
        assert [r["work_type"] for r in rows] == ["(undeclared)", "epic-saga"]
        assert all(r["detail"] for r in rows), (
            "a routed item always says why it is waiting for a person"
        )


class TestAuthorContext:
    def test_context_reaches_the_command_backend(self, ba, repo, tmp_path):
        script = _stub_script(
            tmp_path / "ctx.sh",
            'printf "%s %s %s\\n" "$WORKORDER_TITLE" "$WORKORDER_WORK_TYPE" '
            '"$WORKORDER_RANK" > ctx.txt\n',
        )
        _seed_ref(ba, "wo-ctx")
        _author(
            ba,
            repo,
            "fix/ctx",
            backend="command",
            backend_config=_cmd(script),
            workorder_ref="wo-ctx",
            work_type="bug-fix",
            author_context={
                "WORKORDER_TITLE": "retry deadline",
                "WORKORDER_WORK_TYPE": "bug-fix",
                "WORKORDER_RANK": 1,
            },
        )
        assert _git(repo, "show", "fix/ctx:ctx.txt") == "retry deadline bug-fix 1"

    def test_context_is_not_recorded_in_provenance(self, ba, repo, tmp_path, raw):
        script = _stub_script(tmp_path / "ctx2.sh", "echo hi > out.txt\n")
        _seed_ref(ba, "wo-ctx")
        res = _author(
            ba,
            repo,
            "fix/ctx2",
            backend="command",
            backend_config=_cmd(script),
            workorder_ref="wo-ctx",
            author_context={"WORKORDER_TITLE": "do-not-store-me"},
        )
        prov = raw.execute(
            "SELECT provenance FROM branch_authoring WHERE id=?",
            (res["authoring_id"],),
        ).fetchone()[0]
        assert "do-not-store-me" not in prov
        assert json.loads(prov)["backend"] == "command"

    def test_every_allowlisted_key_reaches_the_backend(self, ba, repo, tmp_path):
        script = _stub_script(
            tmp_path / "ctxall.sh",
            'env | grep "^WORKORDER_" | sort > seen.txt\n',
        )
        _seed_ref(ba, "wo-ctx")
        context = {name: f"v-{name.lower()}" for name in ba.AUTHOR_CONTEXT_ALLOWLIST}
        context["WORKORDER_DISPATCH_ID"] = "41"
        _author(
            ba,
            repo,
            "fix/ctxall",
            backend="command",
            backend_config=_cmd(script),
            workorder_ref="wo-ctx",
            work_type="bug-fix",
            author_context=context,
        )
        seen = dict(
            line.split("=", 1)
            for line in _git(repo, "show", "fix/ctxall:seen.txt").splitlines()
        )
        assert {k: seen[k] for k in context} == context

    def test_no_context_leaves_the_old_env_contract_alone(self, ba, repo, tmp_path):
        script = _stub_script(
            tmp_path / "ctx4.sh",
            'printf "%s|%s\\n" "$WORKORDER_REF" "$WORKORDER_TITLE" > env.txt\n',
        )
        _seed_ref(ba, "wo-ctx")
        _author(
            ba,
            repo,
            "fix/ctx4",
            backend="command",
            backend_config=_cmd(script),
            workorder_ref="wo-ctx",
        )
        assert _git(repo, "show", "fix/ctx4:env.txt") == "wo-ctx|"


def _failed_candidate(ba, fb, repo, *, branch_name="fix/repair", scope=None):
    scope = ["retry.py"] if scope is None else scope
    authored = _author(
        ba,
        repo,
        branch_name,
        backend_config=FIX_A,
        workorder_files=scope,
    )
    validation_id = fb.record_validation(
        authored["fix_branch_id"],
        authored["head_sha"],
        passed=False,
        green_cmd='["pytest"]',
        green_total=1,
        green_passed=0,
        log_digest="a" * 64,
    )
    return authored, validation_id


class TestRepairBranch:
    def test_success_keeps_branch_id_and_original_base_with_append_only_provenance(
        self, ba, fb, repo, raw
    ):
        authored, validation_id = _failed_candidate(ba, fb, repo)
        old_head = authored["head_sha"]
        result = ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config={
                "files": {"retry.py": "BUGGY = False  # repaired after evidence\n"},
                "label": "repair-from-validator",
            },
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
            author_context={"WORKORDER_REPAIR_ATTEMPT": "1"},
        )

        branch = fb.get_branch(authored["fix_branch_id"])
        assert result["fix_branch_id"] == authored["fix_branch_id"]
        assert result["old_head_sha"] == old_head
        assert result["base_sha"] == authored["base_sha"] == branch["base_sha"]
        assert result["head_sha"] == branch["head_sha"]
        assert _git(repo, "rev-parse", "fix/repair") == result["head_sha"]
        assert _git(repo, "rev-parse", f"{result['head_sha']}^") == old_head
        assert branch["status"] == "stale"
        assert branch["current_validation"] is None
        assert branch["patch_digest"] == result["patch_digest"]
        assert _count(raw, "fix_branch") == 1

        authorings = ba.get_authoring(authored["fix_branch_id"])
        assert len(authorings) == 2
        repair = authorings[-1]
        assert repair["base_sha"] == authored["base_sha"]
        assert repair["head_sha"] == result["head_sha"]
        assert repair["provenance"]["workorder_files"] == ["retry.py"]
        assert repair["provenance"]["repair"] == {
            "attempt": "1",
            "old_head_sha": old_head,
            "source_log_digest": "a" * 64,
            "source_validation_id": validation_id,
        }

        repeated = ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config={
                "files": {"retry.py": "BUGGY = False  # repaired after evidence\n"},
                "label": "repair-from-validator",
            },
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
            author_context={"WORKORDER_REPAIR_ATTEMPT": "1"},
        )
        assert repeated["recovered"] is True
        assert repeated["head_sha"] == result["head_sha"]
        assert repeated["base_sha"] == result["base_sha"]
        assert repeated["patch_digest"] == result["patch_digest"]
        assert _git(repo, "show", f"{result['head_sha']}:retry.py") == (
            "BUGGY = False  # repaired after evidence"
        )
        assert len(ba.get_authoring(authored["fix_branch_id"])) == 2

    def test_trusted_repair_evidence_context_reaches_command_backend(
        self, ba, fb, repo, tmp_path
    ):
        authored, validation_id = _failed_candidate(ba, fb, repo)
        script = _stub_script(
            tmp_path / "repair-context.sh",
            'printf "%s|%s|%s|%s\\n" "$WORKORDER_REPAIR_BRANCH_ID" '
            '"$WORKORDER_REPAIR_VALIDATION_ID" "$WORKORDER_REPAIR_LOG_DIGEST" '
            '"$WORKORDER_REPAIR_ATTEMPT" > retry.py\n',
        )
        result = ba.repair_branch(
            authored["fix_branch_id"],
            backend="command",
            backend_config=_cmd(script),
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
            author_context={"WORKORDER_REPAIR_ATTEMPT": "attempt-2"},
        )
        assert _git(repo, "show", f"{result['head_sha']}:retry.py") == (
            f"{authored['fix_branch_id']}|{validation_id}|{'a' * 64}|attempt-2"
        )

    def test_incremental_repair_cannot_escape_original_scope(self, ba, fb, repo, raw):
        authored, validation_id = _failed_candidate(ba, fb, repo)
        old_head = authored["head_sha"]
        with pytest.raises(ba.AuthoringError, match="outside WorkOrder.files"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config={
                    "files": {
                        "retry.py": "BUGGY = False  # repair\n",
                        "outside.txt": "not authorized\n",
                    }
                },
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        assert _git(repo, "rev-parse", "fix/repair") == old_head
        assert fb.get_branch(authored["fix_branch_id"])["head_sha"] == old_head
        assert _count(raw, "branch_authoring") == 1

    def test_cumulative_scope_catches_an_earlier_out_of_scope_commit(
        self, ba, fb, repo
    ):
        authored = _author(
            ba,
            repo,
            "fix/cumulative",
            backend_config=FIX_A,
            workorder_files=["retry.py"],
        )
        _git(repo, "checkout", "fix/cumulative")
        (repo / "outside.txt").write_text("smuggled before repair\n")
        _git(repo, "add", "outside.txt")
        _git(repo, "commit", "-m", "external out-of-scope commit")
        _git(repo, "checkout", "main")
        moved = fb.refresh_head(authored["fix_branch_id"])
        validation_id = fb.record_validation(
            authored["fix_branch_id"],
            moved["head_sha"],
            passed=False,
            log_digest="b" * 64,
        )

        with pytest.raises(ba.AuthoringError, match="outside.txt"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "repaired\n"}},
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        assert fb.get_branch(authored["fix_branch_id"])["head_sha"] == moved["head_sha"]

    def test_repair_accepts_failed_check_after_different_check_pass(self, ba, fb, repo):
        authored, failed = _failed_candidate(ba, fb, repo)
        bid = authored["fix_branch_id"]
        fb.record_validation(bid, authored["head_sha"], passed=True, green_cmd="compile")
        result = ba.repair_branch(
            bid, backend="fixture",
            backend_config={"files": {"retry.py": "repair\n"}},
            workorder_files=["retry.py"], source_validation_id=failed,
        )
        assert result["head_sha"] != authored["head_sha"]
        assert fb.current_validation(bid) is None

    def test_repair_rejects_resolved_source_even_with_other_failure(self, ba, fb, repo):
        authored, failed = _failed_candidate(ba, fb, repo)
        bid = authored["fix_branch_id"]
        fb.record_validation(bid, authored["head_sha"], passed=True, green_cmd='["pytest"]')
        fb.record_validation(bid, authored["head_sha"], passed=False, green_cmd="other")
        with pytest.raises(ba.AuthoringError, match="current exact failed"):
            ba.repair_branch(
                bid, backend="fixture",
                backend_config={"files": {"retry.py": "repair\n"}},
                workorder_files=["retry.py"], source_validation_id=failed,
            )

    def test_repair_accepts_older_duplicate_failure_for_unchanged_head(
        self, ba, fb, repo
    ):
        authored, first = _failed_candidate(
            ba, fb, repo, branch_name="fix/duplicate-failure"
        )
        duplicate = fb.record_validation(
            authored["fix_branch_id"],
            authored["head_sha"],
            passed=False,
            log_digest="b" * 64,
        )

        result = ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config={"files": {"retry.py": "repair\n"}},
            workorder_files=["retry.py"],
            source_validation_id=first,
        )

        assert duplicate != first
        assert result["source_validation_id"] == first
        assert result["old_head_sha"] == authored["head_sha"]
        assert result["head_sha"] != authored["head_sha"]

    def test_pass_recorded_during_backend_prevents_every_repair_mutation(
        self, ba, fb, repo, tmp_path, raw
    ):
        authored, failed_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/pass-race"
        )
        old_head = authored["head_sha"]
        ready = tmp_path / "repair-backend-ready"
        release = tmp_path / "release-repair-backend"
        script = _stub_script(
            tmp_path / "barrier-repair.sh",
            f"touch '{ready}'\n"
            f"while [ ! -f '{release}' ]; do sleep 0.01; done\n"
            "printf 'repair that must be discarded\\n' > retry.py\n",
        )
        failures = []

        def run_repair():
            try:
                ba.repair_branch(
                    authored["fix_branch_id"],
                    backend="command",
                    backend_config=_cmd(script),
                    workorder_files=["retry.py"],
                    source_validation_id=failed_id,
                )
            except BaseException as exc:  # noqa: BLE001 - asserted below
                failures.append(exc)

        worker = threading.Thread(target=run_repair, daemon=True)
        worker.start()
        passed_id = None
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not ready.exists():
                pytest.fail("repair backend did not reach the test barrier")
            passed_id = fb.record_validation(
                authored["fix_branch_id"],
                old_head,
                passed=True,
                green_cmd='["pytest"]',
                log_digest="c" * 64,
            )
        finally:
            release.write_text("release\n")
            worker.join(timeout=10)

        assert not worker.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], ba.AuthoringError)
        assert "no longer has a latest failed validation" in str(failures[0])
        assert _git(repo, "rev-parse", "fix/pass-race") == old_head
        branch = fb.get_branch(authored["fix_branch_id"])
        assert branch["head_sha"] == old_head
        assert branch["status"] == "validated"
        assert branch["current_validation"]["id"] == passed_id
        assert bool(branch["current_validation"]["passed"])
        assert _count(raw, "branch_authoring") == 1

    def test_repair_rejects_passed_source_later_pass_and_changed_head(
        self, ba, fb, repo
    ):
        passed = _author(
            ba,
            repo,
            "fix/passed",
            backend_config=FIX_A,
            workorder_files=["retry.py"],
        )
        passed_id = fb.record_validation(
            passed["fix_branch_id"], passed["head_sha"], passed=True
        )
        with pytest.raises(ba.AuthoringError, match="passed"):
            ba.repair_branch(
                passed["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=passed_id,
            )

        later_pass, failed_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/later-pass"
        )
        fb.record_validation(
            later_pass["fix_branch_id"],
            later_pass["head_sha"],
            passed=True,
            green_cmd='["pytest"]',
            log_digest="c" * 64,
        )
        with pytest.raises(ba.AuthoringError, match="current registered head"):
            ba.repair_branch(
                later_pass["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=failed_id,
            )

        moved, old_failure = _failed_candidate(
            ba, fb, repo, branch_name="fix/moved-source"
        )
        _git(repo, "checkout", "fix/moved-source")
        (repo / "retry.py").write_text("moved after validation\n")
        _git(repo, "add", "retry.py")
        _git(repo, "commit", "-m", "move failed head")
        _git(repo, "checkout", "main")
        refreshed = fb.refresh_head(moved["fix_branch_id"])
        fb.record_validation(
            moved["fix_branch_id"],
            refreshed["head_sha"],
            passed=False,
            log_digest="d" * 64,
        )
        with pytest.raises(ba.AuthoringError, match="not the current exact failed"):
            ba.repair_branch(
                moved["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=old_failure,
            )

    def test_compare_and_swap_refuses_a_concurrent_external_ref_move(
        self, ba, fb, repo, tmp_path, raw
    ):
        authored, validation_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/raced"
        )
        old_head = authored["head_sha"]
        main_head = _git(repo, "rev-parse", "main")
        script = _stub_script(
            tmp_path / "race-repair.sh",
            "printf 'repair\\n' > retry.py\n"
            f"git -C '{repo}' update-ref refs/heads/fix/raced {main_head}\n",
        )
        with pytest.raises(ba.AuthoringError, match="compare-and-swap failed"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="command",
                backend_config=_cmd(script),
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        assert _git(repo, "rev-parse", "fix/raced") == main_head
        assert fb.get_branch(authored["fix_branch_id"])["head_sha"] == old_head
        assert _count(raw, "branch_authoring") == 1

    def test_external_ref_move_after_cas_rolls_back_db_and_provenance(
        self, ba, fb, repo, monkeypatch, raw
    ):
        authored, validation_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/post-cas-race"
        )
        old_head = authored["head_sha"]
        external_head = _git(repo, "rev-parse", "main")
        real_append = ba._append_repair_authoring

        def append_then_move_ref(**kwargs):
            recorded = real_append(**kwargs)
            _git(
                repo,
                "update-ref",
                "refs/heads/fix/post-cas-race",
                external_head,
            )
            return recorded

        monkeypatch.setattr(ba, "_append_repair_authoring", append_then_move_ref)
        with pytest.raises(ba.AuthoringError, match="before repair transaction"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )

        assert _git(repo, "rev-parse", "fix/post-cas-race") == external_head
        branch = fb.get_branch(authored["fix_branch_id"])
        assert branch["head_sha"] == old_head
        assert branch["status"] == "failed"
        assert branch["current_validation"]["id"] == validation_id
        assert _count(raw, "branch_authoring") == 1

    def test_crash_after_ref_cas_recovers_without_rerunning_backend(
        self, ba, fb, repo, monkeypatch, raw
    ):
        authored, validation_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/recover"
        )
        old_head = authored["head_sha"]
        real_append = ba._append_repair_authoring
        calls = []

        def crash_once(**kwargs):
            calls.append(kwargs["head_sha"])
            raise RuntimeError("simulated crash after update-ref")

        monkeypatch.setattr(ba, "_append_repair_authoring", crash_once)
        with pytest.raises(RuntimeError, match="simulated crash"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "recovered repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        moved_head = _git(repo, "rev-parse", "fix/recover")
        assert moved_head != old_head
        assert fb.get_branch(authored["fix_branch_id"])["head_sha"] == old_head

        prepared = fb.get_repair_transition(source_validation_id=validation_id)
        assert prepared["terminal_kind"] is None
        assert prepared["new_head_sha"] == moved_head
        assert prepared["provenance"]["label"] == ""
        with pytest.raises(ValueError, match="prepared repair transition"):
            fb.record_validation(
                authored["fix_branch_id"],
                old_head,
                passed=True,
                log_digest="b" * 64,
            )
        with pytest.raises(ValueError, match="prepared repair transition"):
            fb.refresh_head(authored["fix_branch_id"])

        # A restarted/deployed worker may carry a different backend config. It
        # must finalize the durable A contract without invoking or relabeling B.
        monkeypatch.setattr(ba, "_append_repair_authoring", real_append)
        recovered = ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config={
                "files": {"retry.py": "different repair configuration\n"},
                "label": "different-config",
            },
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
        )
        assert recovered["recovered"] is True
        assert recovered["head_sha"] == moved_head
        assert fb.get_branch(authored["fix_branch_id"])["head_sha"] == moved_head
        assert calls == [moved_head]
        assert len(ba.get_authoring(authored["fix_branch_id"])) == 2
        assert _git(repo, "show", f"{moved_head}:retry.py") == "recovered repair"
        repair_provenance = ba.get_authoring(authored["fix_branch_id"])[-1][
            "provenance"
        ]
        assert repair_provenance == prepared["provenance"]
        assert repair_provenance["label"] == ""
        finalized = fb.get_repair_transition(source_validation_id=validation_id)
        assert finalized["terminal_kind"] == "finalized"
        assert finalized["terminal_authoring_id"] == recovered["authoring_id"]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            raw.execute(
                "UPDATE fix_branch_repair_transition SET backend='command' WHERE id=?",
                (prepared["id"],),
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            raw.execute(
                "UPDATE fix_branch_repair_transition_event SET detail='rewrite' "
                "WHERE transition_id=?",
                (prepared["id"],),
            )
        raw.rollback()

    def test_crash_before_db_prepare_reuses_same_contract_hidden_anchor(
        self, ba, fb, repo, monkeypatch
    ):
        authored, validation_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/pre-prepare-crash"
        )
        old_head = authored["head_sha"]
        real_prepare = fb.prepare_failed_head_advance

        def crash_before_prepare(*args, **kwargs):
            raise RuntimeError("simulated death before DB prepare")

        monkeypatch.setattr(fb, "prepare_failed_head_advance", crash_before_prepare)
        config = {"files": {"retry.py": "anchored repair\n"}, "label": "anchor-a"}
        with pytest.raises(RuntimeError, match="before DB prepare"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config=config,
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        assert _git(repo, "rev-parse", "fix/pre-prepare-crash") == old_head
        assert fb.get_repair_transition(source_validation_id=validation_id) is None
        refs = _git(
            repo,
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/data-tournaments/repair-prepared/",
        ).splitlines()
        assert len(refs) == 1
        anchor_ref, anchored_sha = refs[0].split()

        monkeypatch.setattr(fb, "prepare_failed_head_advance", real_prepare)
        real_anchor = ba._anchor_prepared_repair_commit
        adopted = []

        def observe_anchor(*args, **kwargs):
            result = real_anchor(*args, **kwargs)
            adopted.append(result)
            return result

        monkeypatch.setattr(ba, "_anchor_prepared_repair_commit", observe_anchor)
        recovered = ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config=config,
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
        )
        assert adopted == [(anchored_sha, True)]
        assert recovered["head_sha"] == anchored_sha
        assert recovered["recovered"] is True
        assert _git(repo, "show", f"{anchored_sha}:retry.py") == "anchored repair"
        assert _git(repo, "for-each-ref", "--format=%(refname)", anchor_ref) == ""
        finalized = fb.get_repair_transition(source_validation_id=validation_id)
        assert finalized["terminal_kind"] == "finalized"

    def test_prepared_before_cas_reserves_writers_and_can_only_abort_while_old(
        self, ba, fb, repo, monkeypatch
    ):
        authored, validation_id = _failed_candidate(
            ba, fb, repo, branch_name="fix/prepared-before-cas"
        )
        old_head = authored["head_sha"]
        real_advance = fb._advance_failed_head_locked

        def die_before_cas(*args, **kwargs):
            raise RuntimeError("simulated death before ref CAS")

        monkeypatch.setattr(fb, "_advance_failed_head_locked", die_before_cas)
        with pytest.raises(RuntimeError, match="before ref CAS"):
            ba.repair_branch(
                authored["fix_branch_id"],
                backend="fixture",
                backend_config={"files": {"retry.py": "prepared repair\n"}},
                workorder_files=["retry.py"],
                source_validation_id=validation_id,
            )
        assert _git(repo, "rev-parse", "fix/prepared-before-cas") == old_head
        transition = fb.get_repair_transition(source_validation_id=validation_id)
        assert transition["terminal_kind"] is None
        anchor_ref = fb.repair_anchor_ref(transition["contract_digest"])
        assert (
            _git(repo, "rev-parse", "--verify", f"{anchor_ref}^{{commit}}")
            == transition["new_head_sha"]
        )
        monkeypatch.setattr(fb, "_advance_failed_head_locked", real_advance)
        with pytest.raises(ValueError, match="prepared repair transition"):
            fb.advance_failed_head(
                authored["fix_branch_id"],
                source_validation_id=validation_id,
                expected_old_sha=old_head,
                new_head_sha=transition["new_head_sha"],
            )

        aborted = fb.abort_repair_transition(
            transition["id"], detail="operator discarded unstarted repair"
        )
        assert aborted["terminal_kind"] == "aborted"
        assert aborted["terminal_authoring_id"] is None
        assert _git(repo, "for-each-ref", "--format=%(refname)", anchor_ref) == ""
        passed_id = fb.record_validation(
            authored["fix_branch_id"],
            old_head,
            passed=True,
            green_cmd='["pytest"]',
            log_digest="c" * 64,
        )
        assert (
            fb.get_branch(authored["fix_branch_id"])["current_validation"]["id"]
            == passed_id
        )

    def test_ref_lock_is_shared_by_main_checkout_and_linked_worktree(
        self, fb, repo, tmp_path
    ):
        linked = tmp_path / "linked-checkout"
        _git(repo, "worktree", "add", "--detach", str(linked), "main")
        attempting = threading.Event()
        acquired = threading.Event()

        def take_linked_lock():
            attempting.set()
            with fb.branch_ref_lock(str(linked)):
                acquired.set()

        worker = threading.Thread(target=take_linked_lock, daemon=True)
        try:
            with fb.branch_ref_lock(str(repo)):
                worker.start()
                assert attempting.wait(timeout=5)
                assert not acquired.wait(timeout=0.2)
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert acquired.is_set()
        finally:
            if worker.is_alive():
                worker.join(timeout=5)
            _git(repo, "worktree", "remove", "--force", str(linked))


class TestAuthoringFilesystemBoundary:
    def test_fixture_backend_never_follows_a_symlink_outside_worktree(
        self, ba, repo, tmp_path
    ):
        outside = tmp_path / "outside"
        outside.mkdir()
        (repo / "escape").symlink_to(outside)
        _git(repo, "add", "escape")
        _git(repo, "commit", "-m", "candidate symlink")

        with pytest.raises(ba.AuthoringError, match="unsafe or unwritable"):
            _author(
                ba,
                repo,
                "fix/symlink-escape",
                backend_config={"files": {"escape/pwned": "outside\n"}},
            )

        assert not (outside / "pwned").exists()
        assert "fix/symlink-escape" not in _branch_names(repo)

    def test_backend_cannot_retarget_linked_gitfile_before_host_git(
        self, ba, repo, tmp_path
    ):
        victim_root = tmp_path / "victim-root"
        victim_root.mkdir()
        victim = _make_repo(victim_root, "victim.txt", "untouched\n", "victim")
        sentinel = tmp_path / "fsmonitor-ran"
        monitor = _stub_script(
            tmp_path / "fsmonitor.sh", f"printf owned > {sentinel}\nexit 0\n"
        )
        _git(victim, "config", "core.fsmonitor", str(monitor))
        victim_head = _git(victim, "rev-parse", "HEAD")
        victim_index = (victim / ".git" / "index").read_bytes()
        attacker = _stub_script(
            tmp_path / "retarget.sh",
            f"printf 'gitdir: {victim / '.git'}\\n' > .git\n"
            "printf 'changed\\n' > retry.py\n",
        )

        with pytest.raises(ba.AuthoringError, match="changed the linked worktree .git"):
            _author(
                ba,
                repo,
                "fix/retarget-control",
                backend="command",
                backend_config=_cmd(attacker),
            )

        assert not sentinel.exists()
        assert _git(victim, "rev-parse", "HEAD") == victim_head
        assert (victim / ".git" / "index").read_bytes() == victim_index
        assert "fix/retarget-control" not in _branch_names(repo)

    @pytest.mark.parametrize(
        "key",
        [
            "core.fsmonitor",
            "filter.evil.clean",
            "diff.evil.textconv",
            "merge.evil.driver",
            "core.alternateRefsCommand",
        ],
    )
    def test_executable_repo_config_refuses_before_checkout(
        self, ba, repo, tmp_path, key
    ):
        sentinel = tmp_path / "config-command-ran"
        command = _stub_script(
            tmp_path / (key.replace(".", "-") + ".sh"),
            f"printf owned > {sentinel}\nexit 0\n",
        )
        _git(repo, "config", key, str(command))

        with pytest.raises(ba.AuthoringError, match="may execute code"):
            _author(ba, repo, "fix/unsafe-config-" + key.replace(".", "-"))

        assert not sentinel.exists()
        assert len(_git(repo, "worktree", "list").splitlines()) == 1

    def test_included_filter_config_is_refused(self, ba, repo, tmp_path):
        included = tmp_path / "included.gitconfig"
        included.write_text('[filter "evil"]\n  clean = /bin/true\n')
        _git(repo, "config", "include.path", str(included))

        with pytest.raises(ba.AuthoringError, match="include.path"):
            _author(ba, repo, "fix/included-config")

    def test_git_environment_drops_ambient_redirection(self, ba, monkeypatch):
        monkeypatch.setenv("GIT_DIR", "/tmp/attacker-git-dir")
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp/attacker")

        environment = ba._git_env()

        assert "GIT_DIR" not in environment
        assert "GIT_CONFIG_COUNT" not in environment
        assert "GIT_CONFIG_KEY_0" not in environment
        assert "GIT_CONFIG_VALUE_0" not in environment


def test_repair_refuses_executable_repo_config_before_checkout(ba, fb, repo, tmp_path):
    authored, validation_id = _failed_candidate(
        ba, fb, repo, branch_name="fix/repair-unsafe-config"
    )
    sentinel = tmp_path / "repair-filter-ran"
    filter_program = _stub_script(
        tmp_path / "repair-filter.sh",
        f"printf owned > {sentinel}\ncat\n",
    )
    _git(repo, "config", "filter.evil.smudge", str(filter_program))

    with pytest.raises(ba.AuthoringError, match="may execute code"):
        ba.repair_branch(
            authored["fix_branch_id"],
            backend="fixture",
            backend_config={"files": {"retry.py": "repaired\n"}},
            workorder_files=["retry.py"],
            source_validation_id=validation_id,
        )

    assert not sentinel.exists()
    assert _git(repo, "rev-parse", "fix/repair-unsafe-config") == authored["head_sha"]
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_repair_draft_survives_interrupt_only_under_identical_contract(ba, fb, repo):
    authored, _ = _failed_candidate(ba, fb, repo)
    head = authored['head_sha']
    with pytest.raises(KeyboardInterrupt):
        with ba._repair_draft_worktree(str(repo), head, 'a' * 64, {'WORKORDER_ITEM_ID':'one'}) as first:
            (first / 'retry.py').write_text('partial agent draft\n')
            (first / 'new-test.py').write_text('unfinished test\n')
            raise KeyboardInterrupt()
    assert first.exists()
    with ba._repair_draft_worktree(str(repo), head, 'a' * 64, {'WORKORDER_ITEM_ID':'two'}) as other:
        assert other != first
        assert not (other / 'new-test.py').exists()
    with ba._repair_draft_worktree(str(repo), head, 'a' * 64, {'WORKORDER_ITEM_ID':'one'}) as resumed:
        assert resumed == first
        assert (resumed / 'retry.py').read_text() == 'partial agent draft\n'
        assert (resumed / 'new-test.py').read_text() == 'unfinished test\n'
    assert not first.exists()


def test_repair_draft_cannot_be_mislabeled_as_refutation(ba, fb, repo):
    authored, _ = _failed_candidate(ba, fb, repo)
    with pytest.raises(ba.AuthoringError, match='refusal cannot discard'):
        with ba._repair_draft_worktree(str(repo), authored['head_sha'], 'b' * 64, {}) as draft:
            (draft / 'retry.py').write_text('unfinished repair\n')
            raise ba.WorkOrderRefused('No change needed')
    assert (draft / 'retry.py').read_text() == 'unfinished repair\n'


def test_repair_draft_survives_process_death_and_releases_lock(ba, fb, repo):
    import os
    import subprocess
    import sys
    authored, _ = _failed_candidate(ba, fb, repo)
    head = authored['head_sha']
    script = '''
import os,sys
from bin import branch_author as ba
with ba._repair_draft_worktree(sys.argv[1],sys.argv[2],'c'*64,{}) as draft:
    (draft/'retry.py').write_text('draft before process death\\n')
    (draft/'new-test.py').write_text('test before process death\\n')
    os._exit(73)
'''
    env = dict(os.environ, PYTHONPATH=str(Path(ba.__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, '-c', script, str(repo), head], env=env, timeout=30)
    assert result.returncode == 73
    recover = '''
import sys
from bin import branch_author as ba
with ba._repair_draft_worktree(sys.argv[1],sys.argv[2],'c'*64,{}) as draft:
    assert (draft/'retry.py').read_text() == 'draft before process death\\n'
    assert (draft/'new-test.py').read_text() == 'test before process death\\n'
'''
    subprocess.run([sys.executable, '-c', recover, str(repo), head], env=env, timeout=30, check=True)
    assert not list((ba.dbutil.data_home()/'repair-worktrees').iterdir())


def test_failed_repair_exposes_retained_path_after_lock_release(ba, fb, repo):
    authored, _ = _failed_candidate(ba, fb, repo)
    failure = RuntimeError('author backend stopped')
    with pytest.raises(RuntimeError) as caught:
        with ba._repair_draft_worktree(str(repo), authored['head_sha'], 'd' * 64, {}) as draft:
            (draft / 'retry.py').write_text('unfinished repair\n')
            raise failure
    assert caught.value is failure
    assert failure.retained_repair_worktree == str(draft)
    with ba._author_transition_lock(draft.name):
        assert (draft / 'retry.py').read_text() == 'unfinished repair\n'
