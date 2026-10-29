"""Check-only validation does not manufacture a RED claim."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from bin.workorder import TournamentStanding

from bin import branch_validator, dbutil, deterministic_checks, fix_branches
from tests.test_branch_validator import PAIR_A, PAIR_B, _seed_pairs
from tests.test_fix_branches import (
    _commit,
    _git,
    _make_repo,
    _seed_workorder_ref,
)

_PRODUCTION_RUN_VALIDATION_VMS = deterministic_checks._run_validation_vms
_PRODUCTION_ASSERT_RUNTIME_SOURCE = deterministic_checks._assert_runtime_source


@pytest.fixture(autouse=True)
def _local_test_validator(monkeypatch):
    """Exercise check semantics locally without becoming a production fallback."""
    monkeypatch.setattr(
        deterministic_checks,
        "_prepare_validation_worktree",
        lambda worktree, _environment, _private: (
            deterministic_checks._tracked_inputs(worktree),
            "",
        ),
    )
    monkeypatch.setattr(
        deterministic_checks, "_assert_runtime_source", lambda _environment: None
    )

    def run(
        worktree,
        commands,
        environment,
        _tracked_inputs,
        private_root,
        _trusted_harness_root,
        _trusted_harness_sha256,
    ):
        policy = {
            key: value.replace("{validation-private}", private_root)
            for key, value in environment["process_environment"].items()
        }
        Path(policy["HOME"]).mkdir(parents=True)
        Path(policy["TMPDIR"]).mkdir(parents=True)
        output = []
        for ordinal, command in enumerate(commands, start=1):
            result = subprocess.run(
                # The local PATH may select Nix's interactive Bash, whose host
                # startup files otherwise replace the fingerprinted PATH.
                [environment["shell_program"], "--noprofile", "--norc", "-c", command],
                cwd=worktree,
                env=policy,
                capture_output=True,
                text=True,
                timeout=environment["check_timeout_s"],
                check=False,
            )
            output.append(result.stdout + result.stderr)
            if result.returncode:
                return deterministic_checks.FAILURE_EXIT_BASE + ordinal, "".join(output)
        return 0, "".join(output)

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", run)


def _bash_program() -> str:
    found = shutil.which("bash")
    assert found is not None
    program = Path(found).resolve()
    assert str(program).startswith("/nix/store/")
    return str(program)


def _environment(marker: str = "a") -> dict:
    store_hash = marker * 32
    bash_program = _bash_program()
    return {
        "schema_version": 6,
        "runtime_inputs": [
            str(Path(bash_program).parents[1]),
        ],
        "shell_program": bash_program,
        "runtime_source": f"/nix/store/{store_hash}-validation-source",
        "prepare_program": f"/nix/store/{store_hash}-prepare/bin/prepare",
        "source_repo": f"/nix/store/{store_hash}-campaign-source",
        "source_revision": marker * 40,
        "validator_program": f"/nix/store/{store_hash}-validator/bin/campaign-validator",
        "check_timeout_s": 1200,
        "isolation": {
            "backend": "fresh-microvm-per-gate-v4",
            "concurrency": 1,
            "cpu_model": "max",
            "gate_views": ["candidate-head"],
            "memory_mib": 4096,
            "immutable_runtime_paths": ["node_modules", ".npm-cache"],
            "input_policy": "dual-view-tested-head-overlay-ro-v4",
            "network": "disabled",
            "read_only_mounts": ["nix-store", "trusted-harness", "worktree"],
            "untracked_output_paths": [[]],
            "regenerable_tracked_paths": [[]],
            "vcpu": 2,
            "writable_mounts": ["guest-overlay"],
            "trusted_harness_paths": ["README.md"],
        },
        "execution_environment": {
            "CI": "1",
            "FORCE_COLOR": "0",
            "NO_COLOR": "1",
        },
    }


def _checked(
    tmp_path,
    name: str,
    content: str,
    msg: str,
    commands: list[str],
    *,
    environment: dict | None = None,
) -> tuple:
    """Register a branch off a fresh repo and run ``commands`` on it; returns (repo, branch id, result)."""
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", name)
    _commit(repo, "improvement.txt", content, msg)
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), name)
    environment = environment or _environment()
    environment["isolation"]["untracked_output_paths"] = [[] for _ in commands]
    environment["isolation"]["regenerable_tracked_paths"] = [[] for _ in commands]
    environment["isolation"]["gate_views"] = ["candidate-head" for _ in commands]
    result = deterministic_checks.validate(
        branch_id,
        commands=commands,
        environment=environment,
        scratch_dir=str(tmp_path / "checks"),
    )
    return repo, branch_id, result


def _ranked_branch(tmp_path, name: str):
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", name)
    _commit(repo, "improvement.txt", "candidate\n", "candidate")
    _git(repo, "checkout", "main")
    fix_branches.init()
    workorder_ref = f"{name}-item"
    _seed_workorder_ref(fix_branches, workorder_ref)
    _seed_pairs(fix_branches, PAIR_A, PAIR_B)
    branch_id = fix_branches.register_branch(
        str(repo), name, workorder_ref=workorder_ref
    )
    standing = TournamentStanding(
        points=5,
        played=2,
        rank=1,
        rounds=3,
        pool_id=f"{name}-pool",
        pair_keys=[PAIR_A, PAIR_B],
    )
    environment = _environment()
    environment["isolation"]["untracked_output_paths"] = [[]]
    environment["isolation"]["regenerable_tracked_paths"] = [[]]
    environment["isolation"]["gate_views"] = ["candidate-head"]
    return repo, branch_id, workorder_ref, standing, environment


def test_ordered_checks_stop_and_name_skipped_commands(tmp_data_home, tmp_path):
    repo, _branch_id, result = _checked(
        tmp_path,
        "improvement/fails",
        "worse\n",
        "failing improvement",
        ["true", "false", "touch should-not-exist"],
    )
    assert result["passed"] is False
    assert [check["status"] for check in result["checks"]] == [
        "passed",
        "failed",
        "skipped",
    ]
    assert not (repo / "should-not-exist").exists()


@pytest.mark.parametrize(("command", "passed"), [("true", True), ("false", False)])
def test_exact_pass_and_failure_reuse_without_validator_cpu(
    tmp_data_home, tmp_path, monkeypatch, command, passed
):
    _repo, branch_id, first = _checked(
        tmp_path,
        f"improvement/reuse-{passed}",
        "candidate\n",
        "candidate",
        [command],
    )

    def validator_cpu_must_not_run(*_args, **_kwargs):
        pytest.fail("an exact validation retry must not prepare another validator")

    monkeypatch.setattr(
        deterministic_checks.bv, "_discover_protected", validator_cpu_must_not_run
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=[command],
        environment=_environment(),
        scratch_dir=str(tmp_path / "retry"),
    )

    assert second["passed"] is passed
    assert second["reused"] is True
    assert second["reuse_reason"] == "same-head-commands-environment"
    assert second["validation_id"] == first["validation_id"]
    assert second["reused_validation_id"] == first["validation_id"]
    assert second["environment_digest"] == first["environment_digest"]
    assert len(fix_branches.get_branch(branch_id)["validations"]) == 1


def test_changed_commands_rerun_same_head_and_environment(tmp_data_home, tmp_path):
    _repo, branch_id, first = _checked(
        tmp_path, "improvement/new-command", "candidate\n", "candidate", ["true"]
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=["printf changed"],
        environment=_environment(),
        scratch_dir=str(tmp_path / "changed-command"),
    )

    assert second["reused"] is False
    assert second["validation_id"] != first["validation_id"]
    assert second["environment_digest"] != first["environment_digest"]


def test_exact_production_reuse_backfills_one_ranked_return_edge(
    tmp_data_home, tmp_path, monkeypatch
):
    _repo, branch_id, workorder_ref, standing, environment = _ranked_branch(
        tmp_path, "improvement/ranked-reuse"
    )
    first = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=environment,
        scratch_dir=str(tmp_path / "first"),
    )
    assert first["ranking_evidence_id"] is None

    def validator_cpu_must_not_run(*_args, **_kwargs):
        pytest.fail("an exact validation reuse must not launch another VM")

    monkeypatch.setattr(
        deterministic_checks, "_run_validation_vms", validator_cpu_must_not_run
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=environment,
        scratch_dir=str(tmp_path / "second"),
        standing=standing,
    )
    third = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=environment,
        scratch_dir=str(tmp_path / "third"),
        standing=standing,
    )

    assert second["reused"] is True
    assert third["reused"] is True
    assert second["validation_id"] == first["validation_id"]
    assert third["ranking_evidence_id"] == second["ranking_evidence_id"]
    evidence = branch_validator.ranking_evidence_for_pool(standing.pool_id)
    assert len(evidence) == 1
    assert evidence[0]["workorder_ref"] == workorder_ref

    drifted = TournamentStanding(**{**standing.model_dump(), "points": 4, "rank": 2})
    with pytest.raises(ValueError, match="different ranking evidence"):
        deterministic_checks.validate(
            branch_id,
            commands=["true"],
            environment=environment,
            scratch_dir=str(tmp_path / "drifted"),
            standing=drifted,
        )
    assert len(branch_validator.ranking_evidence_for_pool(standing.pool_id)) == 1


def test_ambiguous_failed_reuse_runs_a_fresh_vm_before_projecting_ranked_evidence(
    tmp_data_home, tmp_path, monkeypatch
):
    _repo, branch_id, _workorder_ref, standing, environment = _ranked_branch(
        tmp_path, "improvement/ranked-failure"
    )
    real_run = deterministic_checks._run_validation_vms
    calls = []

    def counted_run(*args, **kwargs):
        calls.append(1)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", counted_run)
    first = deterministic_checks.validate(
        branch_id,
        commands=["false"],
        environment=environment,
        scratch_dir=str(tmp_path / "first-failure"),
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=["false"],
        environment=environment,
        scratch_dir=str(tmp_path / "ranked-rerun"),
        standing=standing,
    )

    assert calls == [1, 1]
    assert first["passed"] is False
    assert second["passed"] is False
    assert second["reused"] is False
    assert second["validation_id"] != first["validation_id"]
    evidence = branch_validator.ranking_evidence_for_pool(standing.pool_id)
    assert len(evidence) == 1
    assert evidence[0]["validation_id"] == second["validation_id"]
    assert evidence[0]["outcome"] == "failed"


def test_contradictory_legacy_evidence_forces_fresh_production_validation(
    tmp_data_home, tmp_path, monkeypatch
):
    _repo, branch_id, workorder_ref, standing, environment = _ranked_branch(
        tmp_path, "improvement/ambiguous-legacy-pass"
    )
    first = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=environment,
        scratch_dir=str(tmp_path / "legacy-first"),
    )
    branch_validator._ensure_ranking_schema()
    with dbutil.connect() as conn:
        for rank, points in ((1, 5), (2, 4)):
            cur = conn.execute(
                "INSERT INTO ranking_evidence(pool_id,workorder_ref,fix_branch_id,"
                "validation_id,tested_sha,outcome,join_status,join_detail,points,"
                "played,rank,rounds) VALUES (?,?,?,?,?,'passed','joined','',?,?,?,?)",
                (
                    standing.pool_id,
                    workorder_ref,
                    branch_id,
                    first["validation_id"],
                    first["tested_sha"],
                    points,
                    standing.played,
                    rank,
                    standing.rounds,
                ),
            )
            conn.executemany(
                "INSERT INTO ranking_evidence_pair(evidence_id,pair_key) VALUES (?,?)",
                [(int(cur.lastrowid), key) for key in sorted(standing.pair_keys)],
            )
        conn.commit()

    real_run = deterministic_checks._run_validation_vms
    calls = []

    def counted_run(*args, **kwargs):
        calls.append(1)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", counted_run)
    second = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=environment,
        scratch_dir=str(tmp_path / "fresh-after-ambiguity"),
        standing=standing,
    )

    assert calls == [1]
    assert second["reused"] is False
    assert second["validation_id"] != first["validation_id"]
    assert second["ranking_evidence_id"] is not None
    fresh = branch_validator.ranking_evidence(second["ranking_evidence_id"])
    assert fresh["validation_id"] == second["validation_id"]
    assert fresh["standing"]["rank"] == standing.rank


def test_changed_environment_reruns_same_head_and_commands(tmp_data_home, tmp_path):
    _repo, branch_id, first = _checked(
        tmp_path, "improvement/new-environment", "candidate\n", "candidate", ["true"]
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=_environment("b"),
        scratch_dir=str(tmp_path / "changed-environment"),
    )

    assert second["reused"] is False
    assert second["validation_id"] != first["validation_id"]
    assert second["environment_digest"] != first["environment_digest"]


def test_changed_head_reruns_same_commands_and_environment(tmp_data_home, tmp_path):
    repo, branch_id, first = _checked(
        tmp_path, "improvement/new-head", "candidate\n", "candidate", ["true"]
    )
    _git(repo, "checkout", "improvement/new-head")
    new_head = _commit(repo, "second.txt", "more\n", "second candidate")
    _git(repo, "checkout", "main")
    fix_branches.refresh_head(branch_id)

    second = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=_environment(),
        scratch_dir=str(tmp_path / "changed-head"),
    )

    assert second["reused"] is False
    assert second["validation_id"] != first["validation_id"]
    assert second["tested_sha"] == new_head


def test_legacy_validation_without_environment_is_never_reused(tmp_data_home, tmp_path):
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "improvement/legacy")
    _commit(repo, "improvement.txt", "candidate\n", "candidate")
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), "improvement/legacy")
    branch = fix_branches.get_branch(branch_id)
    legacy_id = fix_branches.record_validation(
        branch_id,
        branch["head_sha"],
        passed=False,
        green_cmd='["true"]',
        green_passed=0,
        green_total=1,
    )

    result = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=_environment(),
        scratch_dir=str(tmp_path / "legacy-rerun"),
    )

    assert result["reused"] is False
    assert result["validation_id"] != legacy_id
    assert len(fix_branches.get_branch(branch_id)["validations"]) == 2


def test_environment_refuses_mutable_runtime_paths():
    environment = _environment()
    environment["runtime_inputs"][0] = "/usr/bin/python3"

    with pytest.raises(ValueError, match="immutable /nix/store path"):
        deterministic_checks.environment_fingerprint(["true"], environment)


def test_validation_process_gets_only_the_fingerprinted_environment(
    tmp_data_home, tmp_path, monkeypatch
):
    for key in (
        "OPENROUTER_API_KEY",
        "LLM_HJKL_API_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "HOST_ONLY_SECRET",
        "BASH_ENV",
        "ENV",
    ):
        monkeypatch.setenv(key, f"must-not-leak-{key.lower()}")
    environment = _environment()
    environment["execution_environment"]["VALIDATION_MARKER"] = "intended"
    expected_path = ":".join(
        f"{store_path}/bin" for store_path in environment["runtime_inputs"]
    )
    command = "\n".join(
        [
            "set -eu",
            'test "$VALIDATION_MARKER" = intended',
            f"test \"$PATH\" = '{expected_path}'",
            'test "$GIT_CONFIG_GLOBAL" = /dev/null',
            'test "$GIT_CONFIG_SYSTEM" = /dev/null',
            'test "$TMPDIR" = "$TMP"',
            'test "$TMPDIR" = "$TEMP"',
            'test -d "$HOME"',
            'test -d "$TMPDIR"',
            'case "$HOME" in "$PWD"/*) exit 41 ;; esac',
            'case "$HOME" in */validation-runtime-*/home) ;; *) exit 42 ;; esac',
            *[
                f'test -z "${{{key}+present}}"'
                for key in (
                    "OPENROUTER_API_KEY",
                    "LLM_HJKL_API_KEY",
                    "LANGFUSE_PUBLIC_KEY",
                    "LANGFUSE_SECRET_KEY",
                    "HOST_ONLY_SECRET",
                    "BASH_ENV",
                    "ENV",
                )
            ],
        ]
    )

    _repo, _branch_id, result = _checked(
        tmp_path,
        "improvement/isolated-environment",
        "candidate\n",
        "candidate",
        [command],
        environment=environment,
    )

    assert result["passed"] is True
    policy = result["environment"]["process_environment"]
    assert policy["PATH"] == expected_path
    assert policy["HOME"] == "{validation-private}/home"
    assert policy["TMPDIR"] == "{validation-private}/tmp"
    assert policy["VALIDATION_MARKER"] == "intended"
    assert not set(policy) & {
        "OPENROUTER_API_KEY",
        "LLM_HJKL_API_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "HOST_ONLY_SECRET",
        "BASH_ENV",
        "ENV",
    }


def test_environment_policy_is_versioned_derived_and_tamper_evident():
    environment = _environment()
    normalized = deterministic_checks.normalize_environment(environment)
    normalized["process_environment"]["PATH"] = "/ambient/bin"

    with pytest.raises(ValueError, match="disagrees with derived policy"):
        deterministic_checks.environment_fingerprint(["true"], normalized)

    environment["execution_environment"]["PATH"] = "/ambient/bin"
    with pytest.raises(ValueError, match="cannot override fixed process keys"):
        deterministic_checks.environment_fingerprint(["true"], environment)

    legacy = _environment()
    legacy["schema_version"] = 5
    with pytest.raises(ValueError, match="schema_version must be 6"):
        deterministic_checks.environment_fingerprint(["true"], legacy)


def test_isolation_backend_capacity_and_validator_are_fingerprinted():
    environment = _environment()
    baseline = deterministic_checks.environment_fingerprint(["true"], environment)[0]

    environment["isolation"]["cpu_model"] = "host"
    with pytest.raises(ValueError, match="serial offline microVM"):
        deterministic_checks.environment_fingerprint(["true"], environment)

    environment = _environment()

    environment["isolation"]["memory_mib"] = 8192
    assert (
        deterministic_checks.environment_fingerprint(["true"], environment)[0]
        != baseline
    )

    environment = _environment()
    environment["validator_program"] = environment["validator_program"].replace(
        "a" * 32, "b" * 32
    )
    assert (
        deterministic_checks.environment_fingerprint(["true"], environment)[0]
        != baseline
    )


def test_production_driver_boots_only_the_offline_validator_vm(tmp_path, monkeypatch):
    environment = deterministic_checks.normalize_environment(_environment())
    worktree = tmp_path / "candidate"
    worktree.mkdir()
    private_root = tmp_path / "private"
    private_root.mkdir()
    tracked = [{"path": "README", "kind": "file", "mode": 420, "sha256": "0" * 64}]
    harness = tmp_path / "trusted-base"
    harness.mkdir()
    (harness / "README.md").write_text("trusted\n")
    harness_digest = deterministic_checks._tree_digest(harness, ["README.md"])
    seen = {}

    class Process:
        returncode = 0
        pid = 123

        def __init__(self, argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs

        def communicate(self, timeout=None):
            seen["timeout"] = timeout
            return "validator output", None

    monkeypatch.setattr(deterministic_checks.subprocess, "Popen", Process)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "must-not-cross-boundary")

    returncode, output = _PRODUCTION_RUN_VALIDATION_VMS(
        worktree,
        ["make test"],
        environment,
        tracked,
        str(private_root),
        harness,
        harness_digest,
    )

    assert returncode == 0
    assert output == "validator output"
    assert seen["argv"][0] == environment["validator_program"]
    assert seen["argv"][1:13] == [
        "--disable-networking",
        "--no-allow-ssh",
        "--no-allow-gpg",
        "--no-allow-git",
        "--no-allow-docker",
        "--no-allow-libvirt",
        "--no-mount-home-cache",
        "--no-mount-common-home-folders",
        "--workdir-read-only",
        "--mount",
        f"ro:{harness}",
        "--contract-b64",
    ]
    assert seen["kwargs"]["cwd"] == str(worktree)
    assert seen["kwargs"]["start_new_session"] is True
    assert "must-not-cross-boundary" not in repr(seen)


def test_production_driver_surfaces_only_bounded_infrastructure_tail(
    tmp_path, monkeypatch
):
    environment = deterministic_checks.normalize_environment(_environment())
    worktree = tmp_path / "candidate"
    worktree.mkdir()
    private_root = tmp_path / "private"
    private_root.mkdir()
    harness = tmp_path / "trusted-base"
    harness.mkdir()
    (harness / "README.md").write_text("trusted\n")

    class Process:
        returncode = 1
        pid = 123

        def __init__(self, _argv, **_kwargs):
            pass

        def communicate(self, timeout=None):
            del timeout
            return "discarded\n" + "x" * 20_000 + "\nboundary failure\n", None

    monkeypatch.setattr(deterministic_checks.subprocess, "Popen", Process)
    with pytest.raises(RuntimeError) as caught:
        _PRODUCTION_RUN_VALIDATION_VMS(
            worktree,
            ["make test"],
            environment,
            [{"path": "README", "kind": "file", "mode": 420, "sha256": "0" * 64}],
            str(private_root),
            harness,
            deterministic_checks._tree_digest(harness, ["README.md"]),
        )
    message = str(caught.value)
    assert "infrastructure exit 1" in message
    assert "boundary failure" in message
    assert "discarded" not in message
    assert len(message.encode()) < 17_000


def test_validator_infrastructure_failure_records_no_validation(
    tmp_data_home, tmp_path, monkeypatch
):
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("fresh validation VM unavailable")

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", unavailable)
    with pytest.raises(RuntimeError, match="fresh validation VM unavailable"):
        _repo, branch_id, _result = _checked(
            tmp_path,
            "improvement/no-host-fallback",
            "candidate\n",
            "candidate",
            ["true"],
        )
    branch_id = fix_branches.list_branches()[0]["id"]
    assert fix_branches.get_branch(branch_id)["validations"] == []


def test_timeout_and_per_gate_output_policy_are_fingerprinted():
    environment = _environment()
    baseline = deterministic_checks.environment_fingerprint(["true"], environment)[0]

    changed = _environment()
    changed["check_timeout_s"] = 1199
    assert (
        deterministic_checks.environment_fingerprint(["true"], changed)[0] != baseline
    )

    changed = _environment()
    changed["isolation"]["untracked_output_paths"] = [["dist"]]
    assert (
        deterministic_checks.environment_fingerprint(["true"], changed)[0] != baseline
    )

    changed = _environment()
    changed["isolation"]["untracked_output_paths"] = []
    with pytest.raises(ValueError, match="one policy per command"):
        deterministic_checks.environment_fingerprint(["true"], changed)


def test_production_driver_boots_a_fresh_vm_for_each_gate(tmp_path, monkeypatch):
    environment = deterministic_checks.normalize_environment(_environment())
    environment["isolation"]["untracked_output_paths"] = [[], ["dist"]]
    environment["isolation"]["regenerable_tracked_paths"] = [[], ["report.api.md"]]
    worktree = tmp_path / "candidate"
    environment["isolation"]["gate_views"] = ["candidate-head", "trusted-base"]
    worktree.mkdir()
    private_root = tmp_path / "private"
    private_root.mkdir()
    tracked = [{"path": "README", "kind": "file", "mode": 420, "sha256": "0" * 64}]
    calls = []
    harness = tmp_path / "trusted-base"
    harness.mkdir()
    (harness / "README.md").write_text("trusted\n")
    harness_digest = deterministic_checks._tree_digest(harness, ["README.md"])

    class Process:
        returncode = 0
        pid = 123

        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))

        def communicate(self, timeout=None):
            return "ok\n", None

    monkeypatch.setattr(deterministic_checks.subprocess, "Popen", Process)
    returncode, output = _PRODUCTION_RUN_VALIDATION_VMS(
        worktree,
        ["first", "second"],
        environment,
        tracked,
        str(private_root),
        harness,
        harness_digest,
    )

    assert returncode == 0
    assert output == "ok\nok\n"
    assert len(calls) == 2
    assert calls[0][1]["env"]["HOME"].endswith("gate-1/home")
    assert calls[1][1]["env"]["HOME"].endswith("gate-2/home")
    contracts = []
    for argv, _kwargs in calls:
        encoded = argv[argv.index("--contract-b64") + 1]
        contracts.append(json.loads(__import__("base64").urlsafe_b64decode(encoded)))
    assert [contract["ordinal"] for contract in contracts] == [1, 2]
    assert [contract["command"] for contract in contracts] == ["first", "second"]
    assert contracts[0]["untracked_output_paths"] == []
    assert contracts[1]["untracked_output_paths"] == ["dist"]
    assert contracts[0]["regenerable_tracked_paths"] == []
    assert contracts[1]["regenerable_tracked_paths"] == ["report.api.md"]
    assert all("commands" not in contract for contract in contracts)

    assert [contract["gate_view"] for contract in contracts] == [
        "candidate-head",
        "trusted-base",
    ]


def test_trusted_base_view_is_snapshotted_separately_from_weakened_candidate_test(
    tmp_data_home, tmp_path, monkeypatch
):
    repo = _make_repo(tmp_path)
    (repo / "test").mkdir()
    _commit(repo, "test/existing.spec.js", "trusted assertion\n", "base test")
    _git(repo, "checkout", "-b", "improvement/weaken-test")
    _commit(
        repo, "test/existing.spec.js", "candidate weakened assertion\n", "weaken test"
    )
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), "improvement/weaken-test")
    environment = _environment()
    environment["isolation"]["trusted_harness_paths"] = ["test/existing.spec.js"]
    environment["isolation"]["gate_views"] = ["candidate-head", "trusted-base"]
    environment["isolation"]["untracked_output_paths"] = [[], []]
    environment["isolation"]["regenerable_tracked_paths"] = [[], []]
    seen = {}

    def run(
        worktree,
        commands,
        _environment,
        _tracked,
        _private,
        trusted_harness_root,
        trusted_harness_sha256,
    ):
        seen["candidate"] = (worktree / "test/existing.spec.js").read_text()
        seen["trusted"] = (trusted_harness_root / "test/existing.spec.js").read_text()
        seen["digest"] = trusted_harness_sha256
        return deterministic_checks.FAILURE_EXIT_BASE + 2, "trusted test failed\n"

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", run)
    result = deterministic_checks.validate(
        branch_id,
        commands=["true", "true"],
        environment=environment,
        scratch_dir=str(tmp_path / "dual-view"),
    )

    assert seen["candidate"] == "candidate weakened assertion\n"
    assert seen["trusted"] == "trusted assertion\n"
    assert len(seen["digest"]) == 64
    assert result["passed"] is False
    assert [check["view"] for check in result["checks"]] == [
        "candidate-head",
        "trusted-base",
    ]
    assert result["checks"][1]["status"] == "failed"


def test_trusted_harness_digest_changes_with_type_mode_and_content(tmp_path):
    root = tmp_path / "base"
    root.mkdir()
    item = root / "harness"
    item.write_text("one\n")
    baseline = deterministic_checks._tree_digest(root, ["harness"])
    item.chmod(0o755)
    mode_changed = deterministic_checks._tree_digest(root, ["harness"])
    assert mode_changed != baseline
    item.write_text("two\n")
    assert deterministic_checks._tree_digest(root, ["harness"]) != mode_changed
    item.unlink()
    item.symlink_to("somewhere")
    assert deterministic_checks._tree_digest(root, ["harness"]) != baseline


def test_tracked_manifest_bounds_count_paths_and_sparse_bytes(monkeypatch, tmp_path):
    repo = _make_repo(tmp_path)

    monkeypatch.setattr(deterministic_checks, "_MAX_TRACKED_INPUTS", 0)
    with pytest.raises(RuntimeError, match="input count"):
        deterministic_checks._tracked_inputs(repo)

    monkeypatch.setattr(deterministic_checks, "_MAX_TRACKED_INPUTS", 50_000)
    monkeypatch.setattr(deterministic_checks, "_MAX_TRACKED_PATH_BYTES", 1)
    with pytest.raises(RuntimeError, match="path list"):
        deterministic_checks._tracked_inputs(repo)

    monkeypatch.setattr(
        deterministic_checks, "_MAX_TRACKED_PATH_BYTES", 8 * 1024 * 1024
    )
    monkeypatch.setattr(deterministic_checks, "_MAX_TRACKED_FILE_BYTES", 8)
    tracked = repo / "README.md"
    tracked.write_bytes(b"")
    os.truncate(tracked, 9)

    original_open = deterministic_checks.Path.open

    def no_sparse_read(path, *args, **kwargs):
        if path == tracked:
            pytest.fail("oversized sparse input must be refused before opening")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(deterministic_checks.Path, "open", no_sparse_read)
    with pytest.raises(RuntimeError, match="file byte limit"):
        deterministic_checks._tracked_inputs(repo)


def test_trusted_harness_walk_is_bounded_without_path_rglob(monkeypatch, tmp_path):
    root = tmp_path / "base"
    (root / "harness").mkdir(parents=True)
    (root / "harness" / "one").write_text("1")
    monkeypatch.setattr(
        deterministic_checks.Path,
        "rglob",
        lambda *_args, **_kwargs: pytest.fail("trusted walk must stream"),
    )
    monkeypatch.setattr(deterministic_checks, "_MAX_TRACKED_INPUTS", 1)
    with pytest.raises(RuntimeError, match="entry/path budget"):
        deterministic_checks._tree_digest(root, ["harness"])


def test_validation_rejects_timeout_argument_that_disagrees_with_identity(
    tmp_data_home, tmp_path
):
    environment = _environment()
    environment["check_timeout_s"] = 1199
    with pytest.raises(ValueError, match="disagrees with the pinned"):
        _repo, _branch, _result = _checked(
            tmp_path,
            "improvement/timeout-drift",
            "candidate\n",
            "candidate",
            ["true"],
            environment=environment,
        )


def test_runtime_source_claim_must_be_the_driver_tree(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    driver = runtime / "bin" / "deterministic_checks.py"
    driver.write_text("# exact runtime\n")
    monkeypatch.setattr(deterministic_checks, "__file__", str(driver))

    _PRODUCTION_ASSERT_RUNTIME_SOURCE({"runtime_source": str(runtime)})

    stale = tmp_path / "stale"
    stale.mkdir()
    with pytest.raises(RuntimeError, match="runtime source mismatch"):
        _PRODUCTION_ASSERT_RUNTIME_SOURCE({"runtime_source": str(stale)})


def test_runtime_mismatch_precedes_reuse_vm_and_validation_row(
    tmp_data_home, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        deterministic_checks,
        "_assert_runtime_source",
        _PRODUCTION_ASSERT_RUNTIME_SOURCE,
    )

    def must_not_run(*_args, **_kwargs):
        pytest.fail("runtime mismatch must refuse before validation VM")

    monkeypatch.setattr(deterministic_checks, "_run_validation_vms", must_not_run)
    with pytest.raises(RuntimeError, match="runtime source mismatch"):
        _checked(
            tmp_path,
            "improvement/stale-runtime",
            "candidate\n",
            "candidate",
            ["true"],
            environment=_environment(),
        )

    branch = fix_branches.list_branches()[0]
    assert fix_branches.get_branch(branch["id"])["validations"] == []


def test_locked_callback_fences_normal_record_and_exact_reuse(tmp_data_home, tmp_path):
    repo = _make_repo(tmp_path)
    _git(repo, "checkout", "-b", "improvement/fenced")
    _commit(repo, "improvement.txt", "candidate\n", "candidate")
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), "improvement/fenced")
    seen = []

    def fence(conn):
        assert conn.in_transaction
        seen.append(
            conn.execute("SELECT COUNT(*) FROM fix_branch_validation").fetchone()[0]
        )

    first = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=_environment(),
        scratch_dir=str(tmp_path / "first"),
        before_record_locked=fence,
    )
    second = deterministic_checks.validate(
        branch_id,
        commands=["true"],
        environment=_environment(),
        scratch_dir=str(tmp_path / "second"),
        before_record_locked=fence,
    )

    assert seen == [0, 0, 1]
    assert first["reused"] is False
    assert second["reused"] is True


def test_locked_callback_refusal_rolls_back_without_validation(tmp_data_home, tmp_path):
    repo = _make_repo(tmp_path, fname="test.js", content="base\n")
    _git(repo, "checkout", "-b", "improvement/fenced-refusal")
    _commit(repo, "test.js", "forged\n", "tamper tests")
    _git(repo, "checkout", "main")
    fix_branches.init()
    branch_id = fix_branches.register_branch(str(repo), "improvement/fenced-refusal")

    def stale(_conn):
        raise RuntimeError("stale scheduler lease")

    with pytest.raises(RuntimeError, match="stale scheduler lease"):
        deterministic_checks.validate(
            branch_id,
            commands=["node test.js"],
            environment=_environment(),
            scratch_dir=str(tmp_path / "refusal"),
            before_record_locked=stale,
        )
    assert fix_branches.get_branch(branch_id)["validations"] == []


def test_test_outputs_require_a_protected_harness_and_cannot_cover_whole_tree():
    environment = _environment()
    environment['isolation']['untracked_output_paths'] = [['test/generated']]
    with pytest.raises(ValueError, match='protected harness root'):
        deterministic_checks.normalize_environment(environment)
    environment['isolation']['trusted_harness_paths'] = ['test']
    assert deterministic_checks.normalize_environment(environment)['isolation']['untracked_output_paths'] == [['test/generated']]
    for path in ['test', 'tests', '.git/config', 'node_modules/generated']:
        environment['isolation']['untracked_output_paths'] = [[path]]
        with pytest.raises(ValueError, match='cannot include'):
            deterministic_checks.normalize_environment(environment)


def test_vm_hard_timeout_preserves_bounded_console_tail(tmp_path, monkeypatch):
    environment = deterministic_checks.normalize_environment(_environment())
    private = tmp_path / 'private'
    private.mkdir()
    kills = []

    class Process:
        pid = 123
        def __init__(self, *_args, **_kwargs):
            pass
        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('validator', timeout)
            return 'discarded-prefix' + 'x' * 20000 + '\nvalidation guest setup stalled', None

    monkeypatch.setattr(deterministic_checks.subprocess, 'Popen', Process)
    monkeypatch.setattr(deterministic_checks.os, 'killpg', lambda *args: kills.append(args))
    with pytest.raises(RuntimeError, match='exceeded hard timeout') as error:
        _PRODUCTION_RUN_VALIDATION_VMS(tmp_path, ['true'], environment, [], str(private), tmp_path, 'a' * 64)
    message = str(error.value)
    assert message.endswith('validation guest setup stalled')
    assert 'discarded-prefix' not in message
    assert len(message) < 12400
    assert kills == [(123, deterministic_checks.signal.SIGKILL)]
