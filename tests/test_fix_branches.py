"""bin/fix_branches.py, SHA-bound branch-fix persistence, over real temp git repos; no network."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

from bin import dbutil


def _env() -> dict:
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_SYSTEM="/dev/null",
        GIT_AUTHOR_NAME="test",
        GIT_AUTHOR_EMAIL="test@example.invalid",
        GIT_COMMITTER_NAME="test",
        GIT_COMMITTER_EMAIL="test@example.invalid",
    )
    return env


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=_env(),
        check=True,
    )
    return proc.stdout.strip()


def _commit(repo: Path, fname: str, content: str, msg: str) -> str:
    (repo / fname).write_text(content)
    _git(repo, "add", fname)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(
    root: Path, fname: str = "README.md", content: str = "hello\n", msg: str = "initial"
) -> Path:
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)],
        capture_output=True,
        env=_env(),
        check=True,
    )
    _commit(repo, fname, content, msg)
    return repo


def _make_fix_branch(repo: Path, name: str = "fix/widget") -> str:
    _git(repo, "checkout", "-b", name)
    sha = _commit(repo, "fix.txt", "the fix\n", "fix: widget")
    _git(repo, "checkout", "main")
    return sha


@pytest.fixture
def fb(tmp_data_home, monkeypatch):
    from bin import fix_branches as mod

    monkeypatch.setenv("DT_OPERATOR", "changeme")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "test-session")
    mod.init()
    return mod


@pytest.fixture
def repo(tmp_path) -> Path:
    return _make_repo(tmp_path)


def _policy(catalog, scope="branchfix:*", approvers=("changeme",)):
    return catalog.create_policy(
        name=f"approval-{scope}",
        kind="approval",
        rule={"approvers": list(approvers), "scope": scope},
    )


def _validate_current(fb, bid, **overrides):
    """Record a passing validation of the branch's current head."""
    b = fb.get_branch(bid)
    return fb.record_validation(
        bid,
        b["head_sha"],
        **{
            "passed": True,
            "red_cmd": "./red.sh",
            "red_intended": 2,
            "red_observed": 2,
            "green_cmd": "./green.sh",
            "green_total": 5,
            "green_passed": 5,
            "guard_total": 3,
            "guard_passed": 3,
            **overrides,
        },
    )


def _seed_workorder_ref(mod, ref: str) -> None:
    """Make ``ref`` resolvable as a domain name in the module's DB."""
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO domain(name, generator_prompt, "
            "judge_prompt, corpus_source) VALUES (?, '', '', '{}')",
            (ref,),
        )
        conn.commit()


def _registered(fb, repo: Path, **kw) -> int:
    """Create fix/widget and register it; returns the branch id."""
    _make_fix_branch(repo)
    return fb.register_branch(str(repo), "fix/widget", **kw)


def _approved_branch(fb, catalog, repo) -> int:
    """Register + validate + approve fix/widget; returns the branch id."""
    bid = _registered(fb, repo)
    _validate_current(fb, bid)
    _policy(catalog)
    fb.record_review(bid, reviewer="changeme", decision="approve")
    return bid


def test_concurrent_legacy_migration_rechecks_schema_after_write_lock(
    tmp_data_home,
):
    from bin import catalog, fix_branches

    catalog.init()
    database = tmp_data_home / "judgements.db"
    with dbutil.connect() as conn:
        conn.execute("DROP TABLE fix_branch_validation")
        conn.executescript(
            """
            CREATE TABLE fix_branch_validation (
              id INTEGER PRIMARY KEY,
              fix_branch_id INTEGER NOT NULL,
              tested_sha TEXT NOT NULL,
              green_cmd TEXT,
              passed INTEGER NOT NULL
            );
            """
        )
        conn.commit()

    blocker = sqlite3.connect(str(database), timeout=5)
    blocker.execute("BEGIN IMMEDIATE")
    read_legacy_schema = threading.Event()
    failures = []

    def migrate_after_blocker() -> None:
        conn = sqlite3.connect(str(database), timeout=5)
        conn.set_trace_callback(
            lambda sql: (
                read_legacy_schema.set()
                if sql.startswith("PRAGMA table_info")
                else None
            )
        )
        try:
            fix_branches._ensure_validation_schema(conn)
        except BaseException as exc:
            failures.append(exc)
        finally:
            conn.close()

    contender = threading.Thread(target=migrate_after_blocker)
    contender.start()
    assert read_legacy_schema.wait(timeout=2)

    blocker.execute(
        "ALTER TABLE fix_branch_validation ADD COLUMN environment_digest TEXT"
    )
    blocker.execute(
        "ALTER TABLE fix_branch_validation ADD COLUMN environment_json TEXT"
    )
    blocker.commit()
    blocker.close()
    contender.join(timeout=5)

    assert not contender.is_alive()
    assert failures == []
    with dbutil.connect(readonly=True) as conn:
        columns = fix_branches._validation_columns(conn)
        indexes = {
            row[1] for row in conn.execute("PRAGMA index_list(fix_branch_validation)")
        }
    assert {"environment_digest", "environment_json"} <= columns
    assert "idx_fix_branch_validation_environment" in indexes


class TestRegister:
    def test_happy_path(self, fb, repo):
        fix_sha = _make_fix_branch(repo)
        main_sha = _git(repo, "rev-parse", "main")
        _seed_workorder_ref(fb, "wo-7")
        bid = fb.register_branch(str(repo), "fix/widget", workorder_ref="wo-7")
        b = fb.get_branch(bid)
        assert b["head_sha"] == fix_sha
        assert b["base_sha"] == main_sha
        assert b["status"] == "registered"
        assert b["workorder_ref"] == "wo-7"
        assert len(b["patch_digest"]) == 64

    def test_patch_digest_is_stable(self, fb, repo, tmp_path):
        """Same patch content => same digest, even from a distinct clone."""
        bid1 = _registered(fb, repo)
        d1 = fb.get_branch(bid1)["patch_digest"]
        clone = tmp_path / "clone"
        subprocess.run(
            ["git", "clone", "--branch", "fix/widget", str(repo), str(clone)],
            capture_output=True,
            env=_env(),
            check=True,
        )
        bid2 = fb.register_branch(str(clone), "fix/widget", base="origin/main")
        assert fb.get_branch(bid2)["patch_digest"] == d1

    def test_patch_is_group_readable_and_repairs_legacy_permissions(self, fb, repo):
        bid = _registered(fb, repo)
        branch = fb.get_branch(bid)
        path = fb._diffs_dir() / (branch["patch_digest"] + ".patch")
        assert path.stat().st_mode & 0o777 == 0o640
        original = path.read_bytes()
        path.chmod(0o600)
        assert fb._patch_digest(str(repo), branch["base_sha"], branch["head_sha"]) == branch["patch_digest"]
        assert path.stat().st_mode & 0o777 == 0o640
        assert path.read_bytes() == original

    def test_merge_commits_rejected(self, fb, repo):
        _git(repo, "checkout", "-b", "side")
        _commit(repo, "side.txt", "side\n", "side work")
        _git(repo, "checkout", "main")
        _git(repo, "checkout", "-b", "fix/merged")
        _commit(repo, "fix.txt", "fix\n", "fix work")
        _git(repo, "merge", "--no-ff", "-m", "merge side", "side")
        _git(repo, "checkout", "main")
        with pytest.raises(ValueError, match="merge commits"):
            fb.register_branch(str(repo), "fix/merged")


def _seed_finding(mod, slug="widget-crash") -> int:
    """Create project -> campaign -> finding; returns the finding id."""
    from bin import campaigns, catalog

    catalog.create_project(name="proj-lineage")
    campaigns.create_campaign(
        project="proj-lineage", name="camp-lineage", kind="bugsweep"
    )
    return campaigns.create_finding(campaign="camp-lineage", slug=slug)


def _seed_pending(mod) -> int:
    """Insert eval_template -> job_configuration -> pending_judgement;
    returns the pending_judgement id."""
    with dbutil.connect() as conn:
        cur = conn.execute(
            "INSERT INTO eval_template(name, version, output_definition) "
            "VALUES ('t-lineage', 1, '{}')"
        )
        cur = conn.execute(
            "INSERT INTO job_configuration(template_id, rater_type) VALUES (?, 'llm')",
            (cur.lastrowid,),
        )
        cur = conn.execute(
            "INSERT INTO pending_judgement(config_id, tournament_db_path, "
            "match_id, trace_payload) VALUES (?, '/tmp/t.db', 1, '{}')",
            (cur.lastrowid,),
        )
        conn.commit()
        return cur.lastrowid


class TestLineage:
    """register_branch fail-closed workorder_ref/finding resolution."""

    def test_dangling_workorder_ref_refused(self, fb, repo):
        _make_fix_branch(repo)
        with pytest.raises(ValueError, match="workorder_ref does not resolve"):
            fb.register_branch(str(repo), "fix/widget", workorder_ref="wo-nowhere")
        assert fb.list_branches() == []

    def test_finding_slug_resolves(self, fb, repo):
        _seed_finding(fb, slug="widget-crash")
        bid = _registered(fb, repo, workorder_ref="widget-crash")
        assert fb.get_branch(bid)["workorder_ref"] == "widget-crash"

    def test_domain_name_resolves(self, fb, repo):
        _seed_workorder_ref(fb, "unity-crashes")
        bid = _registered(fb, repo, workorder_ref="unity-crashes")
        assert fb.get_branch(bid)["workorder_ref"] == "unity-crashes"

    def test_pending_judgement_id_resolves(self, fb, repo):
        pid = _seed_pending(fb)
        bid = _registered(fb, repo, workorder_ref=str(pid))
        assert fb.get_branch(bid)["workorder_ref"] == str(pid)

    def test_existing_finding_id_accepted(self, fb, repo):
        fid = _seed_finding(fb)
        bid = _registered(fb, repo, finding=fid)
        assert fb.get_branch(bid)["finding_id"] == fid

    def test_escape_hatch_does_not_cover_finding(self, fb, repo):
        """allow_unresolved covers the workorder_ref only; a bogus finding id is refused regardless."""
        _make_fix_branch(repo)
        with pytest.raises(ValueError, match="finding 424242 does not exist"):
            fb.register_branch(
                str(repo), "fix/widget", finding=424242, allow_unresolved=True
            )

    def test_cli_allow_unresolved_flag(self, fb, repo, capsys):
        _make_fix_branch(repo)
        assert (
            fb.main(
                [
                    "register",
                    "--repo",
                    str(repo),
                    "--branch",
                    "fix/widget",
                    "--workorder-ref",
                    "wo-cli-dangling",
                    "--allow-unresolved",
                ]
            )
            == 0
        )
        bid = json.loads(capsys.readouterr().out)["id"]
        assert fb.get_branch(bid)["workorder_ref"] == "unresolved-ref:wo-cli-dangling"


class TestRefresh:
    def test_unchanged_head_is_noop(self, fb, repo):
        bid = _registered(fb, repo)
        b = fb.refresh_head(bid)
        assert b["status"] == "registered"

    def test_amend_marks_stale_and_strands_validation(self, fb, repo):
        old_sha = _make_fix_branch(repo)
        bid = fb.register_branch(str(repo), "fix/widget")
        _validate_current(fb, bid)
        assert fb.get_branch(bid)["status"] == "validated"
        assert fb.current_validation(bid) is not None
        _git(repo, "checkout", "fix/widget")
        (repo / "fix.txt").write_text("the better fix\n")
        _git(repo, "add", "fix.txt")
        _git(repo, "commit", "--amend", "-m", "fix: widget v2")
        _git(repo, "checkout", "main")
        b = fb.refresh_head(bid)
        assert b["head_sha"] != old_sha
        assert b["status"] == "stale"
        assert len(b["validations"]) == 1
        assert fb.current_validation(bid) is None

    def test_registration_and_refresh_use_the_branch_when_a_tag_has_the_same_name(
        self, fb, repo
    ):
        old_head = _make_fix_branch(repo)
        main_head = _git(repo, "rev-parse", "refs/heads/main")
        _git(repo, "tag", "fix/widget", main_head)

        bid = fb.register_branch(str(repo), "fix/widget")
        assert fb.get_branch(bid)["head_sha"] == old_head

        _git(repo, "checkout", "--detach", old_head)
        new_head = _commit(repo, "later.txt", "later\n", "advance exact branch")
        _git(repo, "checkout", "main")
        _git(
            repo,
            "update-ref",
            "refs/heads/fix/widget",
            new_head,
            old_head,
        )
        assert fb.refresh_head(bid)["head_sha"] == new_head

    def test_refresh_updates_patch_digest(self, fb, repo):
        bid = _registered(fb, repo)
        d1 = fb.get_branch(bid)["patch_digest"]
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "more.txt", "more\n", "fix: more")
        _git(repo, "checkout", "main")
        b = fb.refresh_head(bid)
        assert b["patch_digest"] != d1

    def test_refresh_rejects_new_merge_commit(self, fb, repo):
        bid = _registered(fb, repo)
        _git(repo, "checkout", "-b", "side2")
        _commit(repo, "s2.txt", "s2\n", "side2")
        _git(repo, "checkout", "fix/widget")
        _git(repo, "merge", "--no-ff", "-m", "merge side2", "side2")
        _git(repo, "checkout", "main")
        with pytest.raises(ValueError, match="merge commits"):
            fb.refresh_head(bid)


class TestRecordValidation:
    def test_environment_provenance_is_paired_and_digest_verified(self, fb, repo, raw):
        bid = _registered(fb, repo)
        branch = fb.get_branch(bid)
        environment_json = json.dumps(
            {"commands": ["true"], "environment": {"runtime": "nix"}},
            sort_keys=True,
            separators=(",", ":"),
        )
        environment_digest = hashlib.sha256(
            environment_json.encode("utf-8")
        ).hexdigest()
        validation_id = fb.record_validation(
            bid,
            branch["head_sha"],
            passed=True,
            green_cmd='["true"]',
            green_total=1,
            green_passed=1,
            environment_digest=environment_digest,
            environment_json=environment_json,
        )
        current = fb.current_validation(bid)
        assert current["id"] == validation_id
        assert current["environment_digest"] == environment_digest
        assert current["environment_json"] == environment_json

        with pytest.raises(ValueError, match=r"sha256\(environment_json\)"):
            fb.record_validation(
                bid,
                branch["head_sha"],
                passed=True,
                environment_digest="0" * 64,
                environment_json=environment_json,
            )
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            raw.execute(
                "INSERT INTO fix_branch_validation"
                "(fix_branch_id,tested_sha,passed,environment_digest) "
                "VALUES (?,?,1,?)",
                (bid, branch["head_sha"], environment_digest),
            )

    def test_failed_validation_sets_failed(self, fb, repo):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False, guard_passed=2)
        b = fb.get_branch(bid)
        assert b["status"] == "failed"
        cv = fb.current_validation(bid)
        assert cv is not None and cv["passed"] == 0

    def test_different_check_pass_preserves_failure_and_blocks_approval(self, fb, repo):
        bid = _registered(fb, repo)
        failed = _validate_current(fb, bid, passed=False, green_cmd="behavior")
        _validate_current(fb, bid, green_cmd="compile")
        assert fb.get_branch(bid)["status"] == "failed"
        assert fb.get_branch(bid)["current_validation"]["id"] == failed
        assert fb.current_validation(bid)["id"] == failed
        with pytest.raises(ValueError, match="approve requires"):
            fb.record_review(bid, reviewer="changeme", decision="approve")
        passed = _validate_current(fb, bid, green_cmd="behavior")
        assert fb.current_validation(bid)["id"] == passed
        assert fb.get_branch(bid)["status"] == "validated"

    def test_cached_compile_pass_does_not_clear_behavior_failure(self, fb, repo):
        bid = _registered(fb, repo)
        environment_json = '{"runtime":"test"}'
        digest = hashlib.sha256(environment_json.encode()).hexdigest()
        compiled = _validate_current(
            fb, bid, green_cmd="compile", environment_json=environment_json,
            environment_digest=digest,
        )
        failed = _validate_current(fb, bid, passed=False, green_cmd="behavior")
        reused = fb.reuse_validation(bid, green_cmd="compile", environment_digest=digest)
        assert reused["id"] == compiled
        assert fb.get_branch(bid)["status"] == "failed"
        assert fb.current_validation(bid)["id"] == failed

    def test_current_validation_is_latest_matching_row(self, fb, repo):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False)
        vid2 = _validate_current(fb, bid, passed=True)
        cv = fb.current_validation(bid)
        assert cv["id"] == vid2 and cv["passed"] == 1
        assert fb.get_branch(bid)["status"] == "validated"


class TestReview:
    @pytest.mark.parametrize("decision", ["approve", "reject", "needs-changes"])
    @pytest.mark.parametrize("operator", [None, "someone-else"])
    def test_review_requires_the_authoritative_reviewer(
        self, fb, repo, catalog, raw, monkeypatch, decision, operator
    ):
        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        _policy(catalog)
        if operator is None:
            monkeypatch.delenv("DT_OPERATOR")
            refusal = "requires DT_OPERATOR"
        else:
            monkeypatch.setenv("DT_OPERATOR", operator)
            refusal = "does not match DT_OPERATOR"

        with pytest.raises(ValueError, match=refusal):
            fb.record_review(bid, reviewer="changeme", decision=decision)

        branch = fb.get_branch(bid)
        assert branch["reviews"] == []
        assert branch["status"] == "validated"
        assert raw.execute("SELECT COUNT(*) FROM approval_event").fetchone()[0] == 0

    def test_approve_with_failed_validation_raises(self, fb, repo, catalog):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False)
        _policy(catalog)
        with pytest.raises(ValueError, match="approve requires a passed validation"):
            fb.record_review(bid, reviewer="changeme", decision="approve")

    def test_approve_without_policy_fails_closed(self, fb, repo):
        from bin.approvals import ApprovalDenied

        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        with pytest.raises(ApprovalDenied):
            fb.record_review(bid, reviewer="changeme", decision="approve")
        b = fb.get_branch(bid)
        assert b["reviews"] == []
        assert b["status"] == "validated"

    def test_approver_outside_scope_denied(self, fb, repo, catalog):
        from bin.approvals import ApprovalDenied

        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        _policy(catalog, scope="release:*")
        with pytest.raises(ApprovalDenied):
            fb.record_review(bid, reviewer="changeme", decision="approve")

    def test_reject_on_failed_branch_ok(self, fb, repo):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False)
        res = fb.record_review(
            bid, reviewer="changeme", decision="reject", rationale="wrong approach"
        )
        assert res["approval_event_id"] is None
        assert fb.get_branch(bid)["status"] == "rejected"

    def test_needs_changes_keeps_validated(self, fb, repo):
        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        fb.record_review(
            bid,
            reviewer="changeme",
            decision="needs-changes",
            rationale="rename the helper",
        )
        assert fb.get_branch(bid)["status"] == "validated"

    def test_head_change_after_approval_marks_stale(self, fb, repo, catalog):
        """Approval stays in history but the branch is no longer approved-current after the head moves."""
        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        _policy(catalog)
        res = fb.record_review(bid, reviewer="changeme", decision="approve")
        assert fb.get_branch(bid)["status"] == "approved"
        approved_sha = fb.get_branch(bid)["head_sha"]
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "late.txt", "late change\n", "late tweak")
        _git(repo, "checkout", "main")
        b = fb.refresh_head(bid)
        assert b["status"] == "stale"
        assert b["head_sha"] != approved_sha
        assert len(b["reviews"]) == 1
        assert b["reviews"][0]["decision"] == "approve"
        assert b["reviews"][0]["tested_sha"] == approved_sha
        assert b["reviews"][0]["approval_event_id"] == res["approval_event_id"]
        assert fb.current_validation(bid) is None


class TestDiffs:
    """register/refresh store the unified diff at $DATA_TOURNAMENTS_HOME/branch-diffs/<patch_digest>.patch; get_branch carries 'diff' (text or None) + 'changed_files'."""

    def test_patch_capture_is_bounded_before_python_retains_it(
        self, fb, repo, monkeypatch
    ):
        _make_fix_branch(repo)
        _seed_workorder_ref(fb, "wo-7")
        monkeypatch.setattr(fb, "MAX_PATCH_BYTES", 2)
        with pytest.raises(ValueError, match="patch exceeds"):
            fb.register_branch(str(repo), "fix/widget", workorder_ref="wo-7")

    def test_existing_patch_cas_object_is_nofollow_and_content_verified(self, fb, repo):
        bid = _registered(fb, repo)
        branch = fb.get_branch(bid)
        path = dbutil.data_home() / "branch-diffs" / f"{branch['patch_digest']}.patch"
        original = path.read_bytes()
        path.write_bytes(b"x" * len(original))
        with pytest.raises(ValueError, match="unsafe or conflicting"):
            fb._patch_digest(str(repo), branch["base_sha"], branch["head_sha"])
        path.unlink()
        target = path.with_name("outside")
        target.write_bytes(original)
        path.symlink_to(target)
        with pytest.raises(ValueError, match="unsafe or conflicting"):
            fb._patch_digest(str(repo), branch["base_sha"], branch["head_sha"])

    def test_get_branch_carries_diff_and_changed_files(self, fb, repo):
        bid = _registered(fb, repo)
        b = fb.get_branch(bid)
        assert b["diff"] is not None
        assert "+the fix" in b["diff"]
        assert b["changed_files"] == [{"status": "A", "path": "fix.txt"}]


class TestMarkShipped:
    def test_approved_flips_to_shipped(self, fb, repo, catalog):
        bid = _approved_branch(fb, catalog, repo)
        fb.mark_shipped(bid)
        assert fb.get_branch(bid)["status"] == "shipped"
        with pytest.raises(ValueError, match="only an approved branch"):
            fb.mark_shipped(bid)


class TestShipState:
    def test_mark_shipping_requires_approved(self, fb, repo):
        bid = _registered(fb, repo)
        with pytest.raises(ValueError, match="only an approved branch"):
            fb.mark_shipping(
                bid, workflow_id="w", tested_sha="s", requested_by="changeme"
            )
        assert fb.latest_ship(bid) is None

    def test_set_ship_outcome_shipped_and_rolled_back(self, fb, repo, catalog):
        bid = _approved_branch(fb, catalog, repo)
        head = fb.get_branch(bid)["head_sha"]
        fb.mark_shipping(
            bid, workflow_id="w1", tested_sha=head, requested_by="changeme"
        )
        fb.set_ship_outcome(bid, "shipped")
        assert fb.get_branch(bid)["status"] == "shipped"
        with pytest.raises(ValueError, match="only a shipping branch"):
            fb.set_ship_outcome(bid, "rolled-back")


class TestQueries:
    def test_list_branches_filters(self, fb, repo):
        _make_fix_branch(repo, "fix/a")
        _make_fix_branch(repo, "fix/b")
        bid_a = fb.register_branch(str(repo), "fix/a")
        fb.register_branch(str(repo), "fix/b")
        _validate_current(fb, bid_a)
        assert len(fb.list_branches()) == 2
        assert [b["branch_name"] for b in fb.list_branches(status="validated")] == [
            "fix/a"
        ]
        assert [b["branch_name"] for b in fb.list_branches(status="registered")] == [
            "fix/b"
        ]


class TestAdvanceHead:
    def test_ref_first_advance_preserves_registered_base_and_is_idempotent(
        self, fb, repo
    ):
        old_head = _make_fix_branch(repo)
        bid = fb.register_branch(str(repo), "fix/widget")
        original = fb.get_branch(bid)
        original_base = original["base_sha"]

        # Advance main as well: the registered base must stay pinned instead of
        # being recomputed from whatever the default branch means now.
        _commit(repo, "main-later.txt", "later\n", "main moved")
        _git(repo, "checkout", "fix/widget")
        new_head = _commit(repo, "fix.txt", "the repaired fix\n", "repair")
        _git(repo, "checkout", "main")

        advanced = fb.advance_head(
            bid, expected_old_sha=old_head, new_head_sha=new_head
        )
        assert advanced["id"] == bid
        assert advanced["base_sha"] == original_base
        assert advanced["head_sha"] == new_head
        assert advanced["status"] == "stale"
        assert advanced["patch_digest"] != original["patch_digest"]
        assert "+the repaired fix" in advanced["diff"]

        repeated = fb.advance_head(
            bid, expected_old_sha=old_head, new_head_sha=new_head
        )
        assert repeated["head_sha"] == new_head
        assert repeated["base_sha"] == original_base
        assert repeated["patch_digest"] == advanced["patch_digest"]

    def test_wrong_expected_old_sha_does_not_mutate_registered_head(self, fb, repo):
        old_head = _make_fix_branch(repo)
        bid = fb.register_branch(str(repo), "fix/widget")
        base_sha = fb.get_branch(bid)["base_sha"]
        _git(repo, "checkout", "fix/widget")
        new_head = _commit(repo, "repair.txt", "repair\n", "repair")
        _git(repo, "checkout", "main")

        with pytest.raises(ValueError, match="expected old head"):
            fb.advance_head(bid, expected_old_sha=base_sha, new_head_sha=new_head)
        current = fb.get_branch(bid)
        assert current["head_sha"] == old_head
        assert current["base_sha"] == base_sha

    def test_advance_refuses_a_requested_head_that_is_not_the_branch_tip(
        self, fb, repo
    ):
        old_head = _make_fix_branch(repo)
        bid = fb.register_branch(str(repo), "fix/widget")
        _git(repo, "checkout", "fix/widget")
        new_head = _commit(repo, "repair.txt", "repair\n", "repair")
        later_head = _commit(repo, "race.txt", "race\n", "external race")
        _git(repo, "checkout", "main")

        with pytest.raises(ValueError, match="not requested new head"):
            fb.advance_head(bid, expected_old_sha=old_head, new_head_sha=new_head)
        assert _git(repo, "rev-parse", "fix/widget") == later_head
        assert fb.get_branch(bid)["head_sha"] == old_head

    def test_validation_head_check_and_verdict_are_atomic_against_failed_advance(
        self, fb, repo, monkeypatch
    ):
        old_head = _make_fix_branch(repo)
        bid = fb.register_branch(str(repo), "fix/widget")
        failed_id = fb.record_validation(
            bid,
            old_head,
            passed=False,
            log_digest="a" * 64,
        )
        _git(repo, "checkout", "fix/widget")
        new_head = _commit(repo, "repair.txt", "repair\n", "repair")
        _git(repo, "checkout", "main")
        # The repair commit exists, but the cooperating repair protocol has not
        # advanced the shared ref yet.  Keep the ref on the registered head so
        # this test isolates DB serialization; raw ref drift has a dedicated
        # rollback regression.
        _git(repo, "update-ref", "refs/heads/fix/widget", old_head, new_head)

        validation_read = threading.Event()
        release_validation = threading.Event()
        advance_started = threading.Event()
        advance_done = threading.Event()
        validation_results = []
        validation_failures = []
        advance_failures = []
        real_get_row = fb._get_row

        def pause_after_validation_head_read(conn, fix_branch_id):
            row = real_get_row(conn, fix_branch_id)
            if threading.current_thread().name == "validation-head-race":
                validation_read.set()
                if not conn.in_transaction:
                    raise AssertionError(
                        "validation read occurred without the write transaction"
                    )
                if not release_validation.wait(timeout=5):
                    raise AssertionError("validation race barrier timed out")
            return row

        monkeypatch.setattr(fb, "_get_row", pause_after_validation_head_read)

        def validate_old_head():
            try:
                validation_results.append(
                    fb.record_validation(
                        bid,
                        old_head,
                        passed=True,
                        log_digest="b" * 64,
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - asserted below
                validation_failures.append(exc)

        def advance_failed_head():
            advance_started.set()
            try:
                branch = fb.get_branch(bid)
                provenance = {
                    "backend": "fixture",
                    "workorder_files": ["**"],
                    "repair": {
                        "source_validation_id": failed_id,
                        "source_log_digest": "a" * 64,
                        "old_head_sha": old_head,
                        "attempt": "race",
                    },
                }
                fb.prepare_failed_head_advance(
                    bid,
                    source_validation_id=failed_id,
                    expected_old_sha=old_head,
                    new_head_sha=new_head,
                    patch_digest=fb._patch_digest(
                        str(repo), branch["base_sha"], new_head
                    ),
                    backend="fixture",
                    contract_digest="c" * 64,
                    provenance=provenance,
                )
            except BaseException as exc:  # noqa: BLE001 - asserted below
                advance_failures.append(exc)
            finally:
                advance_done.set()

        validator = threading.Thread(
            target=validate_old_head, name="validation-head-race", daemon=True
        )
        advance = threading.Thread(target=advance_failed_head, daemon=True)
        validator.start()
        assert validation_read.wait(timeout=5)
        advance.start()
        assert advance_started.wait(timeout=2)
        assert not advance_done.wait(timeout=0.1), (
            "failed-head advance committed between validation head check and insert"
        )
        release_validation.set()
        validator.join(timeout=10)
        advance.join(timeout=10)

        assert not validator.is_alive()
        assert not advance.is_alive()
        assert validation_failures == []
        assert len(validation_results) == 1
        assert len(advance_failures) == 1
        assert isinstance(advance_failures[0], ValueError)
        assert "latest failed validation" in str(advance_failures[0])
        branch = fb.get_branch(bid)
        assert branch["head_sha"] == old_head
        assert branch["status"] == "validated"
        assert branch["current_validation"]["id"] == validation_results[0]
        assert bool(branch["current_validation"]["passed"])
        assert fb.get_repair_transition(source_validation_id=failed_id) is None


def test_current_repair_schema_read_never_executes_ddl(fb, monkeypatch):
    """The hot read path trusts the installed version and remains read-only."""
    monkeypatch.setattr(
        fb,
        "_REPAIR_TRANSITION_SCHEMA",
        ("THIS WOULD FAIL IF CURRENT-SCHEMA READS REPLAYED DDL",),
    )
    assert fb.get_repair_transition(fix_branch_id=999_999) is None
