"""Campaign automation: one click, durable pauses, bounded VM dispatch."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from bin import (
    campaign_automation,
    campaign_loop,
    campaign_vm_agent,
    campaigns,
    catalog,
    dbutil,
    deterministic_checks,
    domains,
)


def _enqueue(max_improvements=1):
    return campaign_automation.enqueue(
        "js-sdk-improvements", max_improvements=max_improvements, actor="alice"
    )


@pytest.fixture
def automation_home(tmp_data_home, monkeypatch):
    catalog.init()
    catalog.create_project(name="js-sdk-toolchain")
    campaigns.create_campaign(
        project="js-sdk-toolchain",
        name="js-sdk-improvements",
        kind="featuresweep",
        objective="at most ten ranked improvements",
        base_commit="abc123",
    )
    domains.create_domain(
        name="js-sdk-improvements-work",
        description="ranked improvements",
        corpus_source={"kind": "inline", "items": []},
    )
    monkeypatch.setenv("DT_OPERATOR", "alice")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "test-session")
    campaign_loop.add_member(
        "js-sdk-improvements", "alice", role="owner", actor="alice"
    )
    return tmp_data_home

@pytest.fixture
def vm_bridge(automation_home, monkeypatch):
    from tests.test_fix_branches import _git, _make_repo

    source_root = automation_home / "vm-source-fixture"
    source_root.mkdir()
    repo = _make_repo(source_root)
    worktree = automation_home / "vm-linked-worktree"
    _git(repo, "worktree", "add", "-b", "vm-fixture", str(worktree), "main")
    monkeypatch.chdir(worktree)
    for key, value in (
        ("WORKORDER_DOMAIN", "js-sdk-improvements-work"),
        ("WORKORDER_ITEM_ID", "item-1"),
        ("WORKORDER_DISPATCH_ID", "42"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        campaign_vm_agent.dispatch,
        "queue",
        lambda _domain: [SimpleNamespace(item_id="item-1", payload={"title": "Improve"})],
    )
    source_repo = automation_home / "vm-source-repo"
    worktree = automation_home / "authoring-worktree"
    subprocess.run(["git", "init", "-q", str(source_repo)], check=True)
    subprocess.run(
        ["git", "-C", str(source_repo), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_repo), "config", "user.name", "Test User"],
        check=True,
    )
    (source_repo / "README.md").write_text("trusted fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source_repo), "add", "README.md"], check=True)
    subprocess.run(
        ["git", "-C", str(source_repo), "commit", "-q", "-m", "fixture"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(source_repo), "worktree", "add", "-q", str(worktree)],
        check=True,
    )
    monkeypatch.chdir(worktree)
    store = automation_home / "nix-store"
    store.mkdir()
    sandbox_config = store / "campaign-hermes-sandbox.json"
    sandbox_config.write_bytes(campaign_vm_agent._TRUSTED_SANDBOX_CONFIG_BYTES)
    monkeypatch.setattr(campaign_vm_agent, "_NIX_STORE_ROOT", store)
    monkeypatch.setenv("CAMPAIGN_HERMES_SANDBOX_CONFIG", str(sandbox_config))
    return worktree

def _patch_run(monkeypatch, fake_run):
    monkeypatch.setattr(campaign_vm_agent, "_run_with_live_output", fake_run)

def _entry(
    rank,
    *,
    item_id=None,
    pool_id=None,
    work_type="investigation",
    files=None,
    points=1,
    played=1,
    rounds=1,
    pair_keys=None,
):
    files = list(files or [])
    payload = {
        "title": f"item {rank}",
        "work_order": {"work_type": work_type, "files": files},
    }
    content = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return SimpleNamespace(
        key=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        item_id=item_id or f"item-{rank}", rank=rank, work_type=work_type,
        destination=("human-queue" if work_type == "investigation" else "branch-author"),
        title=f"item {rank}", points=points, played=played, payload=payload,
        workorder_files=files,
        standing=SimpleNamespace(
            pool_id=pool_id or f"pool-{rank}", points=points, played=played,
            rounds=rounds, pair_keys=list(pair_keys or []),
        ),
    )

def _refuses(match, sql, params):
    with (
        pytest.raises(sqlite3.IntegrityError, match=match),
        dbutil.connect() as conn,
    ):
        conn.execute(sql, params)

def _validation_environment(marker="a"):
    store_hash = marker * 32
    return {
        "schema_version": deterministic_checks.ENVIRONMENT_SCHEMA_VERSION,
        "runtime_inputs": [f"/nix/store/{store_hash}-bash"],
        "shell_program": f"/nix/store/{store_hash}-bash/bin/bash",
        "runtime_source": f"/nix/store/{store_hash}-source",
        "source_repo": f"/nix/store/{store_hash}-campaign-source",
        "source_revision": marker * 40,
        "prepare_program": f"/nix/store/{store_hash}-prepare/bin/prepare",
        "validator_program": f"/nix/store/{store_hash}-validator/bin/campaign-validator",
        "check_timeout_s": 1200,
        "isolation": {
            "backend": "fresh-microvm-per-gate-v4",
            "concurrency": 1,
            "cpu_model": "max",
            "gate_views": ["candidate-head"],
            "immutable_runtime_paths": ["node_modules", ".npm-cache"],
            "input_policy": "dual-view-tested-head-overlay-ro-v4",
            "memory_mib": 4096,
            "network": "disabled",
            "read_only_mounts": ["nix-store", "trusted-harness", "worktree"],
            "regenerable_tracked_paths": [[]],
            "trusted_harness_paths": ["package.json"],
            "untracked_output_paths": [[]],
            "vcpu": 2,
            "writable_mounts": ["guest-overlay"],
        },
        "execution_environment": {
            "CI": "1",
            "FORCE_COLOR": "0",
            "NO_COLOR": "1",
        },
    }

def _worker_env(monkeypatch, automation_home, commands='["true"]'):
    monkeypatch.setenv("CAMPAIGN_WORKER_REPO", str(automation_home / "worker-repo"))
    monkeypatch.setenv("CAMPAIGN_VALIDATION_COMMANDS", commands)
    monkeypatch.setenv(
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
        json.dumps(_validation_environment(), separators=(",", ":")),
    )

def _patch_authored_branch(monkeypatch, current_validation):
    from bin import dispatch, fix_branches

    monkeypatch.setattr(campaign_automation, "_relay_preflight", lambda: {"ok": True})
    monkeypatch.setattr(
        dispatch,
        "dispatch_domain",
        lambda *_args, **_kwargs: [SimpleNamespace(outcome=dispatch.OUTCOME_ALREADY_DISPATCHED)],
    )
    monkeypatch.setattr(dispatch, "queue", lambda *_args, **_kwargs: [_entry(1)])
    monkeypatch.setattr(
        dispatch,
        "dispatched",
        lambda *_args, **_kwargs: [
            {"outcome": dispatch.OUTCOME_AUTHORED, "workorder_ref": "item-1", "fix_branch_id": 7}
        ],
    )
    monkeypatch.setattr(fix_branches, "current_validation", lambda _id: current_validation)

def _fake_http_client(get):
    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, url, **_kwargs):
            return get(url)

    return FakeClient

def _prepare_program(tmp_path, monkeypatch, script):
    prepare = tmp_path / "prepare"
    prepare.write_text(script, encoding="utf-8")
    prepare.chmod(0o755)
    monkeypatch.setenv("CAMPAIGN_PREPARE_PROGRAM", str(prepare))
    return prepare

def test_automation_init_migrates_legacy_validation_fingerprints(tmp_data_home):
    catalog.init()
    with dbutil.connect() as conn:
        conn.execute("DROP TABLE fix_branch_validation")
        conn.executescript(
            """
            CREATE TABLE fix_branch_validation (
              id INTEGER PRIMARY KEY,
              fix_branch_id INTEGER NOT NULL,
              tested_sha TEXT NOT NULL,
              red_cmd TEXT,
              red_intended INTEGER,
              red_observed INTEGER,
              green_cmd TEXT,
              green_total INTEGER,
              green_passed INTEGER,
              guard_total INTEGER,
              guard_passed INTEGER,
              passed INTEGER NOT NULL,
              log_digest TEXT,
              created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            INSERT INTO fix_branch_validation
              (fix_branch_id,tested_sha,green_cmd,passed)
              VALUES (7,'legacy-head','["true"]',0);
            """
        )
        conn.commit()

    campaign_automation.init()

    with dbutil.connect() as conn:
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(fix_branch_validation)")
        }
        legacy = conn.execute(
            "SELECT environment_digest,environment_json "
            "FROM fix_branch_validation WHERE id=1"
        ).fetchone()
    assert {"environment_digest", "environment_json"} <= columns
    assert tuple(legacy) == (None, None)

def test_vm_bridge_is_headless_bounded_and_exports_no_host_secrets(
    vm_bridge, monkeypatch
):
    authoring = vm_bridge
    (authoring / "hermes-sandbox.json").write_text(
        '{"backend":"bwrap","paths":["/must-not-mount"]}'
    )
    monkeypatch.chdir(authoring)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "must-not-enter-guest")
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-enter-guest")
    monkeypatch.setenv("UNRELATED_HOST_SECRET", "must-not-enter-guest")
    expected_path = os.environ["PATH"]
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return 0, "done", False

    _patch_run(monkeypatch, fake_run)
    assert campaign_vm_agent.main() == 0
    argv = seen["argv"]
    assert argv[1:5] == [
        "--backend",
        "microvm",
        "--sandbox-config",
        os.environ["CAMPAIGN_HERMES_SANDBOX_CONFIG"],
    ]
    assert str(authoring / "hermes-sandbox.json") not in argv
    assert "--disable-networking" in argv
    assert "HTTP_PROXY=" in argv
    assert not any("18443" in value or "18445" in value for value in argv)
    forward_indexes = [
        index for index, argument in enumerate(argv)
        if argument == "--forward-host-loopback"
    ]
    assert [argv[index + 1] for index in forward_indexes] == [
        "18444", "18446"
    ]
    assert "LM_BASE_URL=http://10.0.2.100:18444/v1" in argv
    assert "NPM_CONFIG_OFFLINE=true" in argv
    assert "PIP_NO_INDEX=1" in argv
    assert "NPM_CONFIG_AUDIT=false" in argv
    assert "LM_API_KEY=campaign-dispatch-42" in argv
    assert "HERMES_MAX_TOKENS=65536" in argv
    assert "HERMES_INTERACTIVE=0" in argv
    assert seen["kwargs"]["timeout"] == 7_200
    assert not any(value.startswith("OPENAI_") for value in argv)
    assert "--oneshot" in argv
    assert "CAMPAIGN_RESULT_PATH=.data-tournaments-work-order-result-v1.json" in argv
    query = argv[argv.index("--query") + 1]
    assert "campaign_result.py refute --reason" in query
    assert "JSON report at `.data-tournaments-work-order-result-v1.json`" in query
    assert "do not use write_file or hand-write JSON" in query
    assert seen["kwargs"]["env"]["PATH"] == expected_path
    assert "must-not-enter-guest" not in repr(seen)


def _seed_vm_repair_context(monkeypatch, log_text="\x1b[31mFAIL\x1b[0m expected 2\n"):
    base_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    Path('README.md').write_text('candidate requiring repair\n')
    subprocess.run(['git', 'add', 'README.md'], check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'candidate requiring repair'], check=True)
    source_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    digest = hashlib.sha256(log_text.encode("utf-8")).hexdigest()
    catalog.cas_write(digest, log_text)
    with dbutil.connect() as conn:
        branch_id = conn.execute(
            "INSERT INTO fix_branch(workorder_ref,repo_path,branch_name,base_sha,"
            "head_sha,patch_digest,status) VALUES (?,?,?,?,?,?,?)",
            (
                "item-1",
                str(Path.cwd()),
                "campaign/repair-me",
                base_sha,
                source_sha,
                "c" * 64,
                "failed",
            ),
        ).lastrowid
        validation_id = conn.execute(
            "INSERT INTO fix_branch_validation(fix_branch_id,tested_sha,"
            "green_cmd,green_total,green_passed,passed,log_digest) "
            "VALUES (?,?,?,?,?,?,?)",
            (branch_id, source_sha, '[\"tests\"]', 1, 0, 0, digest),
        ).lastrowid
        conn.commit()
    for key, value in (
        ("WORKORDER_REPAIR_BRANCH_ID", branch_id),
        ("WORKORDER_REPAIR_VALIDATION_ID", validation_id),
        ("WORKORDER_REPAIR_LOG_DIGEST", digest),
        ("WORKORDER_REPAIR_ATTEMPT", 2),
    ):
        monkeypatch.setenv(key, str(value))
    return branch_id, validation_id, digest, source_sha


def test_vm_bridge_binds_repair_prompt_to_exact_failed_validation(
    vm_bridge, monkeypatch
):
    _branch_id, validation_id, digest, source_sha = _seed_vm_repair_context(
        monkeypatch, "\x1b]0;title\x07\x1b[31mFAIL\x1b[0m\x00 expected 2\n"
    )
    seen = {}

    def fake_run(argv, **_kwargs):
        seen["argv"] = argv
        return 0, "done", False

    _patch_run(monkeypatch, fake_run)
    assert campaign_vm_agent.main() == 0
    query = seen["argv"][seen["argv"].index("--query") + 1]
    assert "bounded repair attempt 2" in query
    assert f"validation {validation_id}" in query
    assert f"sha256:{digest}" in query
    assert source_sha in query
    assert "FAIL" in query
    assert "expected 2" in query
    assert "\x1b" not in query
    assert "\x00" not in query
    assert "untrusted check output or source-review evidence" in query
    assert "WORKORDER_REPAIR_" not in repr(seen["argv"])


def test_vm_bridge_refuses_partial_or_tampered_repair_context(
    vm_bridge, monkeypatch
):
    monkeypatch.setenv("WORKORDER_REPAIR_BRANCH_ID", "7")
    with pytest.raises(ValueError, match="repair context is all-or-nothing"):
        campaign_vm_agent.main()

    branch_id, validation_id, digest, _source_sha = _seed_vm_repair_context(
        monkeypatch, "failed check\n"
    )
    path = (
        dbutil.data_home() / "cas" / "sha256" / digest[:2] / digest
    )
    path.chmod(0o600)
    path.write_text("changed after digest", encoding="utf-8")
    with pytest.raises(ValueError, match="CAS digest check"):
        campaign_vm_agent.main()
    assert branch_id > 0 and validation_id > 0

def test_dispatch_caps_microvm_launches_at_campaign_limit(
    automation_home, monkeypatch
):
    from bin import dispatch
    dispatch.init()

    run = _enqueue(10)
    seen = {}

    def fake_dispatch(_domain, entries, recover_unresolved=False, **kwargs):
        seen["selected_count"] = len(entries)
        seen["recover_unresolved"] = recover_unresolved
        seen["backend_config"] = kwargs["backend_config"]
        records = []
        claimed = []
        count = len(entries)
        with dbutil.connect() as conn:
            for rank in range(1, count + 1):
                entry = entries[rank - 1]
                dispatch_id = int(
                    conn.execute(
                        "INSERT INTO work_dispatch"
                        "(domain_id,dispatch_key,item_id,pool_id,standing_rank,"
                        "points,played,rounds,work_type,destination,outcome,"
                        "workorder_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            run["domain_id"], entry.key, f"item-{rank}",
                            f"pool-{rank}", rank, entry.points, entry.played,
                            entry.standing.rounds, entry.work_type, entry.destination,
                            dispatch.OUTCOME_ROUTED_TO_HUMAN, f"item-{rank}",
                        ),
                    ).lastrowid
                )
                records.append(
                    SimpleNamespace(
                        key=entry.key, item_id=f"item-{rank}",
                        dispatch_id=dispatch_id,
                        outcome=dispatch.OUTCOME_ROUTED_TO_HUMAN,
                        detail="human task",
                    )
                )
                claimed.append((entries[rank - 1], dispatch_id))
            conn.commit()
        for entry, dispatch_id in claimed:
            kwargs["on_dispatch"](entry, dispatch_id, "claimed")
        return records

    _worker_env(monkeypatch, automation_home)
    monkeypatch.setattr(dispatch, "dispatch_selected", fake_dispatch)
    monkeypatch.setattr(
        dispatch,
        "queue",
        lambda *_args, **_kwargs: [_entry(rank) for rank in range(1, 12)],
    )
    monkeypatch.setattr(dispatch, "dispatched", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(campaign_automation, "_relay_preflight", lambda: {"ok": True})

    result = campaign_automation._dispatch_and_validate(run)

    assert seen["selected_count"] == 10
    assert result["dispatched"] == 10
    assert seen["recover_unresolved"] is True
    assert seen["backend_config"]["refusal_exit_code"] == 78
    assert "refusal_marker" not in seen["backend_config"]
    assert result["human_queue"] == 10

def test_selection_snapshot_commits_atomically_and_ignores_later_rank_drift(
    automation_home, monkeypatch
):
    from bin import dispatch

    run = _enqueue()
    entry = _entry(
        1, played=2, pair_keys=["b" * 64, "a" * 64, "a" * 64]
    )

    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE campaign_automation_run SET status='dispatching' WHERE id=?",
            (run["id"],),
        )

    def crash_before_commit(_conn):
        raise KeyboardInterrupt("selection snapshot crash")

    with pytest.raises(KeyboardInterrupt, match="snapshot crash"):
        campaign_automation._record_selection(
            run,
            [entry],
            before_commit=crash_before_commit,
            start_validating=True,
        )
    with dbutil.connect() as conn:
        counts = tuple(
            conn.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM campaign_automation_selection WHERE run_id=?),"
                "(SELECT COUNT(*) FROM campaign_automation_selection_snapshot WHERE run_id=?),"
                "(SELECT COUNT(*) FROM campaign_automation_event "
                " WHERE run_id=? AND status='validating'),"
                "(SELECT status FROM campaign_automation_run WHERE id=?)",
                (run["id"], run["id"], run["id"], run["id"]),
            ).fetchone()
        )
    assert counts == (0, 0, 0, "dispatching")
    inconsistent = _entry(1)
    inconsistent.title = "forged title"
    with pytest.raises(ValueError, match="payload semantics"):
        campaign_automation._record_selection(run, [inconsistent])
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"] == 0


    monkeypatch.setattr(dispatch, "queue", lambda _domain: [entry])
    first = campaign_automation._selected_entries(run, dispatch)
    assert first[0].rank == 1
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM campaign_automation_selection_snapshot WHERE run_id=?",
            (run["id"],),
        ).fetchone()
        assert json.loads(row["pair_keys_json"]) == ["a" * 64, "b" * 64]
        assert row["snapshot_sha256"] == campaign_automation._snapshot_digest(
            int(run["id"]),
            {"item_id": entry.item_id, "standing_rank": 1, "pool_id": "pool-1"},
            row,
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE campaign_automation_selection_snapshot SET points=0 "
                "WHERE run_id=?", (run["id"],)
            )
    changed_evidence = _entry(1, played=2, pair_keys=["c" * 64])
    with pytest.raises(RuntimeError, match="snapshot changed after recording"):
        campaign_automation._record_selection(run, [changed_evidence])


    drifted = _entry(1)
    drifted.rank = 9
    drifted.standing.rank = 9
    drifted.standing.pool_id = "replacement-pool"
    monkeypatch.setattr(dispatch, "queue", lambda _domain: [drifted])
    recovered = campaign_automation._selected_entries(run, dispatch)
    assert recovered[0].rank == 1
    assert recovered[0].standing.pool_id == "pool-1"
    assert recovered[0].key == entry.key


def test_first_validating_transition_atomically_binds_selection_across_restart(
    automation_home, monkeypatch
):
    from bin import dispatch, generate_cards, standings_view

    run = _enqueue()
    entry = _entry(1, played=2, pair_keys=["a" * 64])
    queue_calls = []

    monkeypatch.setattr(
        campaign_automation,
        "_domain_counts",
        lambda _domain_id: {"matches": 1, "human": 0, "llm": 0, "errors": 0},
    )
    monkeypatch.setattr(
        generate_cards,
        "advance_round",
        lambda _domain_id: {"status": generate_cards.ROUND_COMPLETE},
    )
    monkeypatch.setattr(standings_view, "materialise", lambda: None)

    def original_queue(_domain):
        queue_calls.append("original")
        return [entry]

    monkeypatch.setattr(dispatch, "queue", original_queue)

    def crash_after_selection(_run, selected_entries=None):
        assert selected_entries is not None
        assert selected_entries[0].item_id == entry.item_id
        raise KeyboardInterrupt("crash after validating selection commit")

    monkeypatch.setattr(
        campaign_automation, "_dispatch_and_validate", crash_after_selection
    )
    with pytest.raises(KeyboardInterrupt, match="validating selection commit"):
        campaign_automation.work_once(run["id"])

    crashed = campaign_automation.get_run(run["id"])
    assert crashed["status"] == "validating"
    validating_events = [
        event for event in crashed["events"] if event["status"] == "validating"
    ]
    assert len(validating_events) == 1
    assert validating_events[0]["detail"]["selection_bound"] is True
    with dbutil.connect() as conn:
        counts = tuple(
            conn.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM campaign_automation_selection WHERE run_id=?),"
                "(SELECT COUNT(*) FROM campaign_automation_selection_snapshot "
                " WHERE run_id=?)",
                (run["id"], run["id"]),
            ).fetchone()
        )
    assert counts == (1, 1)
    assert queue_calls == ["original"]

    drifted = _entry(9, item_id="replacement", pool_id="replacement-pool")

    def drifted_queue(_domain):
        queue_calls.append("drifted")
        return [drifted]

    monkeypatch.setattr(dispatch, "queue", drifted_queue)

    def resumed(current):
        selected = campaign_automation._selected_entries(current, dispatch)
        assert selected[0].item_id == entry.item_id
        assert selected[0].rank == 1
        assert selected[0].standing.pool_id == "pool-1"
        assert selected[0].key == entry.key
        return {"failed": 0, "ready": False}

    monkeypatch.setattr(campaign_automation, "_resume_validation", resumed)
    restarted = campaign_automation.work_once(run["id"])
    assert restarted["status"] == "validating"
    assert queue_calls == ["original"]


def _seed_discard_evidence(run, entry, *, item_b="opponent", verdict="discard-a"):
    pair_key = hashlib.sha256(f"{entry.item_id}:{item_b}".encode()).hexdigest()
    rating_id = f"rating-{entry.item_id}"
    opponent = {
        "title": "opponent",
        "work_order": {"work_type": "change-request", "files": ["src/"]},
    }
    trace = {
        "label": "R2-1",
        "round": 2,
        "pair_key": pair_key,
        "rubric": "pair-wheel-v2",
        "rubric_version": 1,
        "item_a": entry.item_id,
        "item_b": item_b,
        "card_a": entry.payload,
        "card_b": opponent,
        "byes": [],
    }
    with dbutil.connect() as conn:
        config = conn.execute(
            "SELECT config.id,template.id AS template_id,template.version "
            "FROM job_configuration config JOIN eval_template template "
            "ON template.id=config.template_id "
            "WHERE config.rater_type='human' AND config.status='active' "
            "AND template.name='pair-wheel-v2' ORDER BY config.id LIMIT 1"
        ).fetchone()
        pending_id = int(conn.execute(
            "INSERT INTO pending_judgement"
            "(config_id,tournament_db_path,match_id,trace_payload,pair_key,"
            "content_a,content_b,status,rating_id,completed_at,domain_id) "
            "VALUES (?,?,?,?,?,?,?,'done',?,datetime('now'),?)",
            (
                config["id"], f"domain:{run['domain_id']}", 20,
                json.dumps(trace), pair_key,
                json.dumps(entry.payload, sort_keys=True, ensure_ascii=False),
                json.dumps(opponent, sort_keys=True, ensure_ascii=False),
                rating_id, run["domain_id"],
            ),
        ).lastrowid)
        score_id = int(conn.execute(
            "INSERT INTO score"
            "(rating_id,pending_id,template_id,rubric_version,name,data_type,"
            "value,metadata,tournament_db_path,match_id,pair_key) "
            "VALUES (?,?,?,?,?,'CATEGORICAL',?,'{}',?,?,?)",
            (
                rating_id, pending_id, config["template_id"], config["version"],
                "judgement.verdict", verdict, f"domain:{run['domain_id']}",
                20, pair_key,
            ),
        ).lastrowid)
        conn.commit()
    return {"pending_id": pending_id, "score_id": score_id, "pair_key": pair_key}


def test_discarded_selection_is_terminal_restart_safe_and_never_claimed(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, work_type="change-request", files=["src/"])
    campaign_automation._record_selection(run, [entry])
    evidence = _seed_discard_evidence(run, entry)
    record = SimpleNamespace(
        item_id=entry.item_id,
        outcome=dispatch.OUTCOME_DISCARDED_SINCE_QUEUED,
        dispatch_id=None,
        detail="discard-a in round 2 landed after this run read the queue",
    )
    backend_calls = []

    def discarded_before_backend(_domain, entries, **kwargs):
        backend_calls.append([candidate.item_id for candidate in entries])
        assert kwargs["on_dispatch"]
        return [record]

    monkeypatch.setattr(dispatch, "dispatch_selected", discarded_before_backend)
    monkeypatch.setattr(campaign_automation, "_relay_preflight", lambda: {"ok": True})
    records = campaign_automation._dispatch_exact(
        run, {"repo_path": str(automation_home / "repo")}, [entry]
    )
    assert records == [record]
    assert backend_calls == [[entry.item_id]]

    with dbutil.connect() as conn:
        resolution = dict(conn.execute(
            "SELECT * FROM campaign_automation_selection_resolution "
            "WHERE run_id=? AND item_id=?", (run["id"], entry.item_id)
        ).fetchone())
        dispatch_count = conn.execute(
            "SELECT COUNT(*) AS n FROM work_dispatch WHERE domain_id=?",
            (run["domain_id"],),
        ).fetchone()["n"]
    assert dispatch_count == 0
    assert resolution["pending_id"] == evidence["pending_id"]
    assert resolution["score_id"] == evidence["score_id"]
    assert resolution["pair_key"] == evidence["pair_key"]
    assert resolution["verdict"] == "discard-a"
    assert resolution["judgement_round"] == 2

    # A crash after the ledger commit replays idempotently and never returns
    # this immutable selection to dispatch, even if live standings now differ.
    assert campaign_automation._record_discard_resolutions(run, [record], dispatch) == 0
    due, backoff = campaign_automation._dispatch_entries_due(run, [entry])
    assert due == []
    assert backoff is False
    progress = campaign_automation._outcome_projection(
        run, dispatch, environment_digest="a" * 64
    )
    assert progress["dispatched"] == 0
    assert progress["discarded"] == 1
    assert progress["ready"] is True
    assert campaign_automation._maybe_complete(run) is True


def test_discard_resolution_ledger_refuses_tampering_and_later_dispatch(
    automation_home
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, work_type="change-request", files=["src/"])
    campaign_automation._record_selection(run, [entry])
    _seed_discard_evidence(run, entry)
    record = SimpleNamespace(
        item_id=entry.item_id,
        outcome=dispatch.OUTCOME_DISCARDED_SINCE_QUEUED,
        dispatch_id=None,
        detail="discard-a in round 2",
    )
    assert campaign_automation._record_discard_resolutions(run, [record], dispatch) == 1

    with dbutil.connect() as conn:
        resolution = conn.execute(
            "SELECT * FROM campaign_automation_selection_resolution WHERE run_id=?",
            (run["id"],),
        ).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE campaign_automation_selection_resolution SET detail='forged' "
                "WHERE id=?", (resolution["id"],)
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(
                "DELETE FROM campaign_automation_selection_resolution WHERE id=?",
                (resolution["id"],),
            )
        work_id = int(conn.execute(
            "INSERT INTO work_dispatch"
            "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
            "rounds,work_type,destination,outcome,workorder_ref,branch_name) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'claimed',?,?)",
            (
                run["domain_id"], entry.key, entry.item_id,
                entry.standing.pool_id, entry.rank, entry.points, entry.played,
                entry.standing.rounds, entry.work_type, entry.destination,
                entry.item_id, "campaign/forged",
            ),
        ).lastrowid)
        with pytest.raises(sqlite3.IntegrityError, match="resolved campaign selection"):
            conn.execute(
                "INSERT INTO campaign_automation_dispatch"
                "(run_id,item_id,dispatch_id) VALUES (?,?,?)",
                (run["id"], entry.item_id, work_id),
            )
        event = conn.execute(
            "SELECT * FROM campaign_automation_event WHERE id=?",
            (resolution["event_id"],),
        ).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="exact judge discard evidence"):
            conn.execute(
                "INSERT INTO campaign_automation_selection_resolution"
                "(run_id,item_id,dispatch_key,kind,pending_id,score_id,rating_id,"
                "pair_key,verdict,judgement_round,detail,event_id) "
                "VALUES (?,?,?,'discarded-by-judge',?,?,?,?,?,?,?,?)",
                (
                    run["id"], "different-item", entry.key,
                    resolution["pending_id"], resolution["score_id"],
                    resolution["rating_id"], resolution["pair_key"],
                    resolution["verdict"], resolution["judgement_round"],
                    resolution["detail"], event["id"],
                ),
            )


@pytest.mark.parametrize(
    "mutant", ["score-name", "score-template", "card-payload", "duplicate-card-key"]
)
def test_discard_resolution_requires_exact_score_and_card(automation_home, mutant):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, work_type="change-request", files=["src/"])
    campaign_automation._record_selection(run, [entry])
    evidence = _seed_discard_evidence(run, entry)
    rating_id = f"rating-{entry.item_id}"
    detail = "discard-a in round 2"
    event_detail = {
        "event": "selection_discarded",
        "item_id": entry.item_id,
        "dispatch_key": entry.key,
        "pending_id": evidence["pending_id"],
        "score_id": evidence["score_id"],
        "rating_id": rating_id,
        "pair_key": evidence["pair_key"],
        "verdict": "discard-a",
        "round": 2,
        "detail": detail,
    }
    with dbutil.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if mutant == "score-name":
            conn.execute(
                "UPDATE score SET name='judgement.subject.verdict' WHERE id=?",
                (evidence["score_id"],),
            )
        elif mutant == "score-template":
            other = conn.execute(
                "SELECT id FROM eval_template WHERE id<>("
                " SELECT template_id FROM score WHERE id=?) ORDER BY id LIMIT 1",
                (evidence["score_id"],),
            ).fetchone()
            assert other is not None
            conn.execute(
                "UPDATE score SET template_id=? WHERE id=?",
                (other["id"], evidence["score_id"]),
            )
        elif mutant == "card-payload":
            row = conn.execute(
                "SELECT trace_payload FROM pending_judgement WHERE id=?",
                (evidence["pending_id"],),
            ).fetchone()
            trace = json.loads(row["trace_payload"])
            trace["card_a"] = {
                "title": "same item id, changed card",
                "work_order": {"work_type": "change-request", "files": ["src/"]},
            }
            conn.execute(
                "UPDATE pending_judgement SET trace_payload=? WHERE id=?",
                (json.dumps(trace), evidence["pending_id"]),
            )
        else:
            row = conn.execute(
                "SELECT trace_payload FROM pending_judgement WHERE id=?",
                (evidence["pending_id"],),
            ).fetchone()
            trace = json.loads(row["trace_payload"])
            encoded = json.dumps(trace, separators=(",", ":"))
            title = json.dumps(entry.payload["title"])
            needle = f'"card_a":{{"title":{title}'
            duplicated = encoded.replace(
                needle, f'{needle},"title":{title}', 1
            )
            assert duplicated != encoded and json.loads(duplicated) == trace
            conn.execute(
                "UPDATE pending_judgement SET trace_payload=? WHERE id=?",
                (duplicated, evidence["pending_id"]),
            )
        event_id = campaign_automation._event(
            conn,
            run,
            status="validating",
            actor=campaign_automation.WORKER_ACTOR,
            identity_source=campaign_automation.WORKER_IDENTITY_SOURCE,
            source=f"worker:campaign-automation:{run['id']}:discard",
            detail=event_detail,
        )
        with pytest.raises(
            sqlite3.IntegrityError, match="exact judge discard evidence"
        ):
            conn.execute(
                "INSERT INTO campaign_automation_selection_resolution"
                "(run_id,item_id,dispatch_key,kind,pending_id,score_id,rating_id,"
                "pair_key,verdict,judgement_round,detail,event_id) "
                "VALUES (?,?,?,'discarded-by-judge',?,?,?,?,?,?,?,?)",
                (
                    run["id"], entry.item_id, entry.key,
                    evidence["pending_id"], evidence["score_id"], rating_id,
                    evidence["pair_key"], "discard-a", 2, detail, event_id,
                ),
            )
        conn.rollback()


def test_discard_resolution_selects_exact_payload_not_earlier_stale_item(
    automation_home,
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, work_type="change-request", files=["src/"])
    campaign_automation._record_selection(run, [entry])
    stale = _entry(
        9,
        item_id=entry.item_id,
        work_type="change-request",
        files=["src/legacy/"],
    )
    stale_evidence = _seed_discard_evidence(run, stale, item_b="stale-opponent")
    exact_evidence = _seed_discard_evidence(run, entry, item_b="current-opponent")
    record = SimpleNamespace(
        item_id=entry.item_id,
        outcome=dispatch.OUTCOME_DISCARDED_SINCE_QUEUED,
        dispatch_id=None,
        detail="discard-a for the exact selected payload",
    )

    assert campaign_automation._record_discard_resolutions(
        run, [record], dispatch
    ) == 1
    with dbutil.connect() as conn:
        resolution = conn.execute(
            "SELECT pending_id FROM campaign_automation_selection_resolution "
            "WHERE run_id=? AND item_id=?", (run["id"], entry.item_id)
        ).fetchone()
    assert resolution["pending_id"] == exact_evidence["pending_id"]
    assert resolution["pending_id"] != stale_evidence["pending_id"]


def test_snapshot_loader_refuses_nonpayload_tampering_even_with_new_digest(
    automation_home
):
    from bin import dispatch

    run = _enqueue()
    selected, snapshot = campaign_automation._selection_snapshot(
        int(run["id"]), _entry(1)
    )
    duplicated = dict(snapshot)
    duplicated["pair_keys_json"] = json.dumps(["a" * 64, "a" * 64])
    duplicated["snapshot_sha256"] = campaign_automation._snapshot_digest(
        int(run["id"]), selected, duplicated
    )
    forged = dict(snapshot)
    forged["title"] = "forged display contract"
    forged["snapshot_sha256"] = campaign_automation._snapshot_digest(
        int(run["id"]), selected, forged
    )

    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_selection"
            "(run_id,item_id,standing_rank,pool_id) VALUES (?,?,?,?)",
            (run["id"], selected["item_id"], selected["standing_rank"],
             selected["pool_id"]),
        )
        with pytest.raises(sqlite3.IntegrityError, match="exactly describe"):
            campaign_automation._insert_selection_snapshot(
                conn, int(run["id"]), duplicated
            )
        unordered = dict(snapshot)
        unordered["pair_keys_json"] = json.dumps(["b" * 64, "a" * 64])
        unordered["snapshot_sha256"] = campaign_automation._snapshot_digest(
            int(run["id"]), selected, unordered
        )
        with pytest.raises(sqlite3.IntegrityError, match="exactly describe"):
            campaign_automation._insert_selection_snapshot(
                conn, int(run["id"]), unordered
            )
        campaign_automation._insert_selection_snapshot(
            conn, int(run["id"]), forged
        )
        conn.commit()

    with pytest.raises(RuntimeError, match="disagrees with its payload semantics"):
        campaign_automation._selected_entries(run, dispatch)


def test_v2_bound_selection_recovers_from_dispatch_not_live_rank(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, pair_keys=["a" * 64])
    content = json.dumps(entry.payload, sort_keys=True, ensure_ascii=False)
    pool = SimpleNamespace(items={
        entry.item_id: SimpleNamespace(content=content, payload=entry.payload)
    })
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_selection"
            "(run_id,item_id,standing_rank,pool_id) VALUES (?,?,?,?)",
            (run["id"], entry.item_id, entry.rank, entry.standing.pool_id),
        )
        dispatch_id = int(conn.execute(
            "INSERT INTO work_dispatch"
            "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
            "rounds,work_type,destination,outcome,workorder_ref) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run["domain_id"], entry.key, entry.item_id, entry.standing.pool_id,
                entry.rank, entry.points, entry.played, entry.standing.rounds,
                entry.work_type, entry.destination, dispatch.OUTCOME_CLAIMED,
                entry.item_id,
            ),
        ).lastrowid)
        conn.execute(
            "INSERT INTO work_dispatch_pair(dispatch_id,pair_key) VALUES (?,?)",
            (dispatch_id, "a" * 64),
        )
        conn.execute("DROP TRIGGER campaign_automation_dispatch_integrity")
        conn.execute(
            "INSERT INTO campaign_automation_dispatch(run_id,item_id,dispatch_id) "
            "VALUES (?,?,?)", (run["id"], entry.item_id, dispatch_id),
        )
        campaign_automation._execute_schema_script(
            conn, campaign_automation._SELECTION_SNAPSHOT_DDL
        )
        conn.commit()

    drifted = _entry(1)
    drifted.rank = 7
    drifted.standing.rank = 7
    drifted.standing.pool_id = "live-reranked-pool"
    monkeypatch.setattr(
        dispatch, "_load", lambda _domain, _rubric: (
            run["domain_id"], run["domain_name"], pool
        )
    )
    monkeypatch.setattr(dispatch, "queue", lambda _domain: [drifted])

    recovered = campaign_automation._selected_entries(run, dispatch)
    assert recovered[0].rank == 1
    assert recovered[0].standing.pool_id == "pool-1"
    assert recovered[0].standing.pair_keys == ["a" * 64]
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection_snapshot "
            "WHERE run_id=?", (run["id"],)
        ).fetchone()["n"] == 1


def test_v2_unbound_selection_with_rank_drift_blocks_without_backfill(
    automation_home, monkeypatch
):
    from bin import dispatch

    run = _enqueue()
    entry = _entry(1)
    content = json.dumps(entry.payload, sort_keys=True, ensure_ascii=False)
    pool = SimpleNamespace(items={
        entry.item_id: SimpleNamespace(content=content, payload=entry.payload)
    })
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_selection"
            "(run_id,item_id,standing_rank,pool_id) VALUES (?,?,?,?)",
            (run["id"], entry.item_id, entry.rank, entry.standing.pool_id),
        )
        conn.commit()
    drifted = _entry(1)
    drifted.rank = 2
    drifted.standing.rank = 2
    drifted.standing.pool_id = "reranked"
    monkeypatch.setattr(
        dispatch, "_load", lambda _domain, _rubric: (
            run["domain_id"], run["domain_name"], pool
        )
    )
    monkeypatch.setattr(dispatch, "queue", lambda _domain: [drifted])

    with pytest.raises(RuntimeError, match="refusing to invent selection provenance"):
        campaign_automation._selected_entries(run, dispatch)
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_selection_snapshot "
            "WHERE run_id=?", (run["id"],)
        ).fetchone()["n"] == 0


def test_v2_ready_run_snapshots_recoverable_dispatch_before_binding(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(1, pair_keys=["a" * 64])
    content = json.dumps(entry.payload, sort_keys=True, ensure_ascii=False)
    pool = SimpleNamespace(items={
        entry.item_id: SimpleNamespace(content=content, payload=entry.payload)
    })
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_selection"
            "(run_id,item_id,standing_rank,pool_id) VALUES (?,?,?,?)",
            (run["id"], entry.item_id, entry.rank, entry.standing.pool_id),
        )
        dispatch_id = int(conn.execute(
            "INSERT INTO work_dispatch"
            "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
            "rounds,work_type,destination,outcome,workorder_ref,detail) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run["domain_id"], entry.key, entry.item_id, entry.standing.pool_id,
                entry.rank, entry.points, entry.played, entry.standing.rounds,
                entry.work_type, entry.destination,
                dispatch.OUTCOME_ROUTED_TO_HUMAN, entry.item_id,
                "legacy human disposition",
            ),
        ).lastrowid)
        conn.execute(
            "INSERT INTO work_dispatch_pair(dispatch_id,pair_key) VALUES (?,?)",
            (dispatch_id, "a" * 64),
        )
        conn.execute(
            "INSERT INTO work_dispatch_recovery(dispatch_id,source,detail) "
            "VALUES (?,?,?)",
            (
                dispatch_id,
                f"campaign-automation-run:{run['id']}",
                "legacy exact-run recovery",
            ),
        )
        conn.execute(
            "UPDATE campaign_automation_run SET status='ready_for_approval' "
            "WHERE id=?", (run["id"],),
        )
        conn.commit()
    monkeypatch.setattr(
        dispatch, "_load", lambda _domain, _rubric: (
            run["domain_id"], run["domain_name"], pool
        )
    )

    assert campaign_automation._maybe_complete(run) is True
    with dbutil.connect() as conn:
        snapshot = conn.execute(
            "SELECT dispatch_key,pair_keys_json "
            "FROM campaign_automation_selection_snapshot WHERE run_id=?",
            (run["id"],),
        ).fetchone()
        binding = conn.execute(
            "SELECT dispatch_id FROM campaign_automation_dispatch WHERE run_id=?",
            (run["id"],),
        ).fetchone()
    assert snapshot["dispatch_key"] == entry.key
    assert json.loads(snapshot["pair_keys_json"]) == ["a" * 64]
    assert binding["dispatch_id"] == dispatch_id

def test_vm_bridge_refuses_failed_preparation_without_booting_a_guest(
    vm_bridge, monkeypatch, tmp_path
):
    prepare = _prepare_program(
        tmp_path, monkeypatch, "#!/bin/sh\necho lockfile-mismatch >&2\nexit 7\n"
    )

    def failed_prepare(argv, **_kwargs):
        if argv == [str(prepare)]:
            return 7, "lockfile-mismatch", False
        pytest.fail("failed preparation must not boot a VM")

    _patch_run(monkeypatch, failed_prepare)

    with pytest.raises(RuntimeError, match="preparation failed with exit 7"):
        campaign_vm_agent.main()

def test_vm_bridge_refuses_a_run_budget_that_reaches_the_vm_timeout(vm_bridge, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_VM_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("CAMPAIGN_HERMES_RUN_BUDGET_SECONDS", "120")

    with pytest.raises(
        ValueError,
        match="CAMPAIGN_HERMES_RUN_BUDGET_SECONDS must be positive and lower",
    ):
        campaign_vm_agent.main()

def test_vm_bridge_refuses_a_guest_endpoint_outside_the_loopback_bridge(
    vm_bridge, monkeypatch
):
    monkeypatch.setenv("CAMPAIGN_GUEST_LLM_BASE_URL", "https://llm.example.com/v1")

    with pytest.raises(
        ValueError,
        match=r"CAMPAIGN_GUEST_LLM_BASE_URL must be an http://10\.0\.2\.100:PORT URL",
    ):
        campaign_vm_agent.main()

def test_vm_bridge_ignores_network_proxy_and_registry_settings(vm_bridge, monkeypatch):
    monkeypatch.setenv("CAMPAIGN_GUEST_PROXY", "http://10.0.2.100:18443")
    monkeypatch.setenv("CAMPAIGN_GUEST_NPM_REGISTRY", "https://registry.npmjs.org")
    seen = {}
    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return 0, "done", False
    _patch_run(monkeypatch, fake_run)
    assert campaign_vm_agent.main() == 0
    assert not any("18443" in arg or "registry.npmjs.org" in arg for arg in seen["argv"])


@pytest.mark.parametrize("port", [18443, 18445, 22])
def test_vm_bridge_cannot_forward_other_services_as_model_relay(vm_bridge, monkeypatch, port):
    monkeypatch.setenv("CAMPAIGN_GUEST_LLM_BASE_URL", f"http://10.0.2.100:{port}/v1")
    with pytest.raises(ValueError, match="restricted to the local model relay"):
        campaign_vm_agent.main()

def _write_refusal(cwd, reason):
    (Path(cwd) / campaign_vm_agent._RESULT_FILENAME).write_text(
        json.dumps({"status": "refuted", "reason": reason}), encoding="utf-8"
    )

def _assert_zero_exit_failure_retries_then_fails(monkeypatch, capsys, transcript, needle):
    attempts = []

    def failed_run(*_args, **_kwargs):
        attempts.append(1)
        return 0, transcript, False

    _patch_run(monkeypatch, failed_run)

    assert campaign_vm_agent.main() == 70
    assert len(attempts) == 2
    error = capsys.readouterr().err
    assert "automatically retrying the same claim" in error
    assert "reported failure despite exit 0 after 2 VM attempts" in error
    assert needle in error


@pytest.mark.parametrize(
    ("transcript", "needle"),
    [
        ("API call failed after 3 attempts: upstream reset", "API call failed"),
        ("Codex stream produced no bytes", "produced no bytes"),
        (
            "Invalid API response after 2 attempts: missing output",
            "Invalid API response",
        ),
        ("No visible answer was produced", "No visible answer"),
    ],
)
def test_vm_bridge_retries_supported_zero_exit_agent_failures(
    vm_bridge, monkeypatch, capsys, transcript, needle
):
    _assert_zero_exit_failure_retries_then_fails(
        monkeypatch,
        capsys,
        f"normal output before failure\n{transcript}\n",
        needle,
    )


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("127.0.0.1:443", "exact DNS name"),
        ("localhost:443", "exact DNS name"),
        ("example.com", "hostname:port"),
        ("example.com:0", "out of range"),
    ],
)
def test_egress_proxy_refuses_non_exact_destinations(value, message):
    from bin.campaign_egress_proxy import parse_destination

    with pytest.raises(ValueError, match=message):
        parse_destination(value)

def test_egress_allowlist_is_exact_not_suffix_based():
    from bin.campaign_egress_proxy import Destination, parse_allowlist

    allowed = parse_allowlist("llm.example.com:443,registry.npmjs.org:443")
    assert Destination("llm.example.com", 443) in allowed
    assert Destination("evil-llm.example.com", 443) not in allowed
    assert Destination("llm.example.com", 80) not in allowed


def _seed_automatic_repair_run(automation_home, monkeypatch, *, max_improvements=1):
    from bin import branch_author, deterministic_checks, dispatch, fix_branches
    from tests.test_fix_branches import _commit, _make_repo

    _worker_env(monkeypatch, automation_home)
    dispatch.init()
    repo = _make_repo(automation_home)
    (repo / "src").mkdir()
    _commit(repo, "src/base.txt", "base\n", "test: add scoped source")
    monkeypatch.setenv("CAMPAIGN_WORKER_REPO", str(repo))
    run = campaign_automation.enqueue(
        "js-sdk-improvements", max_improvements=max_improvements, actor="alice"
    )
    entries = [
        _entry(rank, work_type="bug-fix", files=["src/", "test/"], points=3)
        for rank in range(1, max_improvements + 1)
    ]
    monkeypatch.setattr(dispatch, "queue", lambda _domain: list(entries))
    campaign_automation._record_selection(run, entries)
    entry = entries[0]
    branch_name = "campaign/js-sdk-improvements/d1-repair"
    source_log_digest = hashlib.sha256(b"source validation failed").hexdigest()
    commands = ["true"]
    environment = _validation_environment()
    environment_digest, environment_json, _normalized = (
        deterministic_checks.environment_fingerprint(commands, environment)
    )
    with dbutil.connect() as conn:
        dispatch_id = int(
            conn.execute(
                "INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,pool_id,"
                "standing_rank,points,played,rounds,work_type,destination,outcome,"
                "workorder_ref,branch_name,detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], entry.key, entry.item_id,
                    entry.standing.pool_id, entry.rank, entry.points, entry.played,
                    entry.standing.rounds, entry.work_type, entry.destination,
                    dispatch.OUTCOME_CLAIMED, entry.item_id, branch_name,
                    "canonical test claim",
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_automation_dispatch"
            "(run_id,item_id,dispatch_id) VALUES (?,?,?)",
            (run["id"], "item-1", dispatch_id),
        )
        conn.commit()

    authored = branch_author.author_branch(
        str(repo),
        base_ref="main",
        branch_name=branch_name,
        backend="fixture",
        backend_config={
            "files": {"src/improvement.txt": "candidate\n"},
            "label": "campaign repair seed",
        },
        workorder_files=["src/", "test/"],
        workorder_ref=entry.item_id,
        work_type=entry.work_type,
        allow_unresolved=True,
        author_context=dispatch.author_context_for(
            entry, domain_name="js-sdk-improvements-work", dispatch_id=dispatch_id
        ),
    )
    dispatch._resolve(
        dispatch_id,
        outcome=dispatch.OUTCOME_AUTHORED,
        branch_name=branch_name,
        fix_branch_id=authored["fix_branch_id"],
        authoring_id=authored["authoring_id"],
        author_attempt_id=authored["author_attempt_id"],
        author_attempt_ordinal=authored["author_attempt_ordinal"],
        author_dispatch_id=authored["author_dispatch_id"],
        author_context_digest=authored["author_context_digest"],
        detail="seeded authored candidate",
    )
    branch_id = int(authored["fix_branch_id"])
    source_sha = str(authored["head_sha"])
    validation_id = int(
        fix_branches.record_validation(
            branch_id,
            source_sha,
            passed=False,
            green_cmd=json.dumps(commands, separators=(",", ":")),
            green_total=1,
            green_passed=0,
            log_digest=source_log_digest,
            environment_digest=environment_digest,
            environment_json=environment_json,
        )
    )
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE campaign_automation_run SET status='validating' WHERE id=?",
            (run["id"],),
        )
        conn.commit()
    monkeypatch.setattr(campaign_automation, "_relay_preflight", lambda: {"ok": True})
    return {
        "run": campaign_automation.get_run(run["id"]),
        "branch_id": branch_id,
        "validation_id": validation_id,
        "source_sha": source_sha,
        "source_log_digest": source_log_digest,
        "repo_path": str(repo),
        "environment_digest": environment_digest,
        "environment_json": environment_json,
    }


def _append_refuted_repair_branch(seed, automation_home):
    """Add a second selected branch and route only that exact repair to a human."""
    from bin import branch_author, dispatch, fix_branches

    source_log_digest = "5" * 64
    entry = _entry(
        2, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    branch_name = "campaign/js-sdk-improvements/d2-refuted"
    with dbutil.connect() as conn:
        dispatch_id = int(
            conn.execute(
                "INSERT INTO work_dispatch(domain_id,dispatch_key,item_id,pool_id,"
                "standing_rank,points,played,rounds,work_type,destination,outcome,"
                "workorder_ref,branch_name,detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    seed["run"]["domain_id"], entry.key, entry.item_id,
                    entry.standing.pool_id, entry.rank, entry.points, entry.played,
                    entry.standing.rounds, entry.work_type, entry.destination,
                    dispatch.OUTCOME_CLAIMED, entry.item_id, branch_name,
                    "canonical second claim",
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_automation_dispatch"
            "(run_id,item_id,dispatch_id) VALUES (?,?,?)",
            (seed["run"]["id"], "item-2", dispatch_id),
        )
        conn.commit()

    authored = branch_author.author_branch(
        seed["repo_path"],
        base_ref="main",
        branch_name=branch_name,
        backend="fixture",
        backend_config={
            "files": {"src/second-improvement.txt": "candidate two\n"},
            "label": "campaign repair seed two",
        },
        workorder_files=["src/", "test/"],
        workorder_ref=entry.item_id,
        work_type=entry.work_type,
        allow_unresolved=True,
        author_context=dispatch.author_context_for(
            entry, domain_name="js-sdk-improvements-work", dispatch_id=dispatch_id
        ),
    )
    dispatch._resolve(
        dispatch_id,
        outcome=dispatch.OUTCOME_AUTHORED,
        branch_name=branch_name,
        fix_branch_id=authored["fix_branch_id"],
        authoring_id=authored["authoring_id"],
        author_attempt_id=authored["author_attempt_id"],
        author_attempt_ordinal=authored["author_attempt_ordinal"],
        author_dispatch_id=authored["author_dispatch_id"],
        author_context_digest=authored["author_context_digest"],
        detail="seeded independently refuted candidate",
    )
    branch_id = int(authored["fix_branch_id"])
    source_sha = str(authored["head_sha"])
    validation_id = int(
        fix_branches.record_validation(
            branch_id,
            source_sha,
            passed=False,
            green_cmd='["true"]',
            green_total=1,
            green_passed=0,
            log_digest=source_log_digest,
            environment_digest=seed["environment_digest"],
            environment_json=seed["environment_json"],
        )
    )

    source = _validation_result(
        seed, validation_id, source_sha, False, source_log_digest, reused=True
    )
    assert campaign_automation._queue_repair(seed["run"], branch_id, source)
    claim = campaign_automation._claim_repair(seed["run"])["claim"]
    assert claim is not None and claim["fix_branch_id"] == branch_id
    campaign_automation._record_repair_refuted(
        seed["run"], claim, "the second work order is not implementable"
    )
    return branch_id


def _validation_result(seed, validation_id, sha, passed, log_digest, *, reused):
    return {
        "validation_id": validation_id,
        "tested_sha": sha,
        "passed": passed,
        "log_digest": log_digest,
        "environment_digest": seed["environment_digest"],
        "reused": reused,
        "reused_validation_id": validation_id if reused else None,
        "reuse_reason": "same-head-commands-environment" if reused else None,
    }


def _reused_source_failure(seed):
    return _validation_result(
        seed, seed["validation_id"], seed["source_sha"], False,
        seed["source_log_digest"], reused=True,
    )


def _install_validation_backend(monkeypatch, seed, *, repaired_passes):
    from bin import deterministic_checks

    calls = []

    def validate(branch_id, **_kwargs):
        assert branch_id == seed["branch_id"]
        with dbutil.connect() as conn:
            branch = conn.execute(
                "SELECT * FROM fix_branch WHERE id=?", (branch_id,)
            ).fetchone()
            prior = conn.execute(
                "SELECT * FROM fix_branch_validation "
                "WHERE fix_branch_id=? AND tested_sha=? ORDER BY id DESC LIMIT 1",
                (branch_id, branch["head_sha"]),
            ).fetchone()
            if prior is not None:
                row = prior
                reused = True
            else:
                passed = bool(repaired_passes)
                digest = hashlib.sha256(
                    f"validation:{branch['head_sha']}:{passed}".encode()
                ).hexdigest()
                validation_id = int(
                    conn.execute(
                        "INSERT INTO fix_branch_validation"
                        "(fix_branch_id,tested_sha,green_cmd,green_total,green_passed,"
                        "passed,log_digest,environment_digest,environment_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            branch_id,
                            branch["head_sha"],
                            '["true"]',
                            1,
                            int(passed),
                            int(passed),
                            digest,
                            seed["environment_digest"],
                            seed["environment_json"],
                        ),
                    ).lastrowid
                )
                conn.execute(
                    "UPDATE fix_branch SET status=? WHERE id=?",
                    ("validated" if passed else "failed", branch_id),
                )
                row = conn.execute(
                    "SELECT * FROM fix_branch_validation WHERE id=?",
                    (validation_id,),
                ).fetchone()
                conn.commit()
                reused = False
        calls.append(str(row["tested_sha"]))
        return _validation_result(
            seed,
            int(row["id"]),
            str(row["tested_sha"]),
            bool(row["passed"]),
            str(row["log_digest"]),
            reused=reused,
        )

    monkeypatch.setattr(deterministic_checks, "validate", validate)
    return calls


def _install_repair_backend(monkeypatch, seed):
    from bin import branch_author

    calls = []

    def repair_branch(branch_id, **kwargs):
        attempt = int(kwargs["author_context"]["WORKORDER_REPAIR_ATTEMPT"])
        assert kwargs["workorder_files"] == ["src/", "test/"]
        assert kwargs["source_validation_id"] > 0
        with dbutil.connect() as conn:
            branch = conn.execute(
                "SELECT base_sha FROM fix_branch WHERE id=?", (branch_id,)
            ).fetchone()
            assert branch is not None
            validation = conn.execute(
                "SELECT * FROM fix_branch_validation WHERE id=?",
                (kwargs["source_validation_id"],),
            ).fetchone()
            new_sha = f"{attempt + 10:x}" * 40
            patch_digest = f"{attempt}" * 64
            provenance = {
                "workorder_files": kwargs["workorder_files"],
                "repair": {
                    "source_validation_id": int(validation["id"]),
                    "source_log_digest": validation["log_digest"],
                    "old_head_sha": validation["tested_sha"],
                    "attempt": str(attempt),
                },
            }
            authoring_id = int(
                conn.execute(
                    "INSERT INTO branch_authoring"
                    "(fix_branch_id,backend,workorder_ref,base_sha,head_sha,"
                    "patch_digest,provenance) VALUES (?,?,?,?,?,?,?)",
                    (
                        branch_id, kwargs["backend"], "item-1", branch["base_sha"],
                        new_sha, patch_digest,
                        json.dumps(provenance, sort_keys=True, separators=(",", ":")),
                    ),
                ).lastrowid
            )
            conn.execute(
                "UPDATE fix_branch SET head_sha=?,patch_digest=?,status='registered' "
                "WHERE id=?",
                (new_sha, patch_digest, branch_id),
            )
            conn.commit()
        calls.append((attempt, kwargs))
        return {
            "fix_branch_id": branch_id,
            "authoring_id": authoring_id,
            "base_sha": branch["base_sha"],
            "old_head_sha": validation["tested_sha"],
            "head_sha": new_sha,
            "patch_digest": patch_digest,
            "backend": kwargs["backend"],
            "workorder_files": kwargs["workorder_files"],
            "source_validation_id": int(validation["id"]),
            "source_log_digest": validation["log_digest"],
            "recovered": False,
        }

    monkeypatch.setattr(branch_author, "repair_branch", repair_branch)
    return calls


def _repair_states(run_id):
    with dbutil.connect() as conn:
        return [
            row["state"]
            for row in conn.execute(
                "SELECT state FROM campaign_automation_repair_event "
                "WHERE run_id=? ORDER BY id",
                (run_id,),
            ).fetchall()
        ]



def _automation_event_names(run_id):
    with dbutil.connect() as conn:
        rows = conn.execute(
            "SELECT detail_json FROM campaign_automation_event "
            "WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
    return [json.loads(row["detail_json"]).get("event") for row in rows]

def test_failed_validation_queues_repairs_and_passes_without_manual_retry(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    validation_calls = _install_validation_backend(
        monkeypatch, seed, repaired_passes=True
    )
    repair_calls = _install_repair_backend(monkeypatch, seed)
    run_id = seed["run"]["id"]

    queued = campaign_automation.work_once(run_id)
    assert queued["status"] == "validating"
    assert _repair_states(run_id) == ["queued"]

    authored = campaign_automation.work_once(run_id)
    assert authored["status"] == "validating"
    assert _repair_states(run_id) == ["queued", "started", "authored"]
    assert len(repair_calls) == 1

    passed = campaign_automation.work_once(run_id)
    assert passed["status"] == "ready_for_approval"
    assert _repair_states(run_id) == ["queued", "started", "authored", "passed"]
    assert validation_calls == [seed["source_sha"], "b" * 40]
    assert passed["repair_events"][-1]["source_log_digest"] == seed[
        "source_log_digest"
    ]
    assert passed["repair_events"][-1]["result_validation_id"] is not None

    with dbutil.connect() as conn:
        activity_types = [
            row["event_type"]
            for row in conn.execute(
                "SELECT event_type FROM campaign_loop_activity "
                "WHERE campaign_id=? AND event_type LIKE 'automation:repair_%' "
                "ORDER BY id",
                (seed["run"]["campaign_id"],),
            ).fetchall()
        ]
        notification_types = [
            row["event_type"]
            for row in conn.execute(
                "SELECT a.event_type FROM campaign_loop_notification n "
                "JOIN campaign_loop_activity a ON a.id=n.activity_id "
                "WHERE n.campaign_id=? AND a.event_type LIKE 'automation:repair_%'",
                (seed["run"]["campaign_id"],),
            ).fetchall()
        ]
    assert activity_types == ["automation:repair_queued", "automation:repair_passed"]
    assert notification_types == activity_types
    assert [name for name in _automation_event_names(run_id) if name and name.startswith("repair_")] == [
        "repair_queued", "repair_passed"
    ]


def test_failed_repair_validation_queues_exactly_one_next_attempt(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    _install_repair_backend(monkeypatch, seed)
    run_id = seed["run"]["id"]

    campaign_automation.work_once(run_id)
    campaign_automation.work_once(run_id)
    result = campaign_automation.work_once(run_id)

    assert result["status"] == "validating"
    assert _repair_states(run_id) == [
        "queued", "started", "authored", "failed", "queued"
    ]
    with dbutil.connect() as conn:
        attempts = conn.execute(
            "SELECT attempt_no,source_validation_id FROM "
            "campaign_automation_repair_event WHERE run_id=? AND state='queued' "
            "ORDER BY attempt_no",
            (run_id,),
        ).fetchall()
    assert [row["attempt_no"] for row in attempts] == [1, 2]
    assert attempts[0]["source_validation_id"] != attempts[1]["source_validation_id"]


def test_three_failed_repairs_exhaust_once_and_route_to_human_decision(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    repair_calls = _install_repair_backend(monkeypatch, seed)
    run_id = seed["run"]["id"]

    campaign_automation.work_once(run_id)
    for _attempt in range(campaign_automation.MAX_REPAIR_ATTEMPTS):
        assert campaign_automation.work_once(run_id)["status"] == "validating"
        result = campaign_automation.work_once(run_id)

    assert result["status"] == "ready_for_approval"
    states = _repair_states(run_id)
    assert states.count("queued") == 3
    assert states.count("started") == 3
    assert states.count("authored") == 3
    assert states.count("failed") == 3
    assert states.count("exhausted") == 1
    assert len(repair_calls) == 3
    assert result["repair_dispositions"] == 1
    repair_names = [name for name in _automation_event_names(run_id) if name and name.startswith("repair_")]
    assert repair_names.count("repair_queued") == 3
    assert repair_names.count("repair_exhausted") == 1


def test_repair_refutation_is_durable_and_reaches_human_decision(
    automation_home, monkeypatch
):
    from bin import branch_author

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    monkeypatch.setattr(
        branch_author,
        "repair_branch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            branch_author.WorkOrderRefused("the expected API does not exist")
        ),
    )
    run_id = seed["run"]["id"]

    campaign_automation.work_once(run_id)
    result = campaign_automation.work_once(run_id)

    assert result["status"] == "ready_for_approval"
    assert _repair_states(run_id) == ["queued", "started", "refuted"]
    assert result["repair_events"][-1]["detail"]["disposition"] == "human-decision"
    assert [name for name in _automation_event_names(run_id) if name and name.startswith("repair_")] == [
        "repair_queued", "repair_refuted"
    ]
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE campaign_automation_run SET status='blocked' WHERE id=?",
            (run_id,),
        )
        conn.commit()
    with pytest.raises(ValueError, match="terminal repair disposition"):
        campaign_automation.retry(run_id, actor="alice")



def test_repair_claim_lease_recovers_without_duplicate_attempt(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    run = seed["run"]
    assert campaign_automation._queue_repair(run, seed["branch_id"], source)
    assert not campaign_automation._queue_repair(run, seed["branch_id"], source)

    first = campaign_automation._claim_repair(run)
    assert first["claim"] is not None
    active = campaign_automation._claim_repair(run)
    assert active["claim"] is None and active["worker_active"]
    assert campaign_automation.get_run(run["id"])["repair_worker_active"]

    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    campaign_automation._expire_repair_lease(
        run, first["claim"], RuntimeError("worker was interrupted")
    )
    recovered = campaign_automation._claim_repair(run)
    assert recovered["claim"]["recovered"] is True
    assert recovered["claim"]["worker_lease_id"] != first["claim"]["worker_lease_id"]
    states = _repair_states(run["id"])
    assert states.count("queued") == 1
    assert states.count("started") == 2
    assert states.count("heartbeat") == 1


def test_worker_death_after_authoring_commit_reclaims_exact_provenance(
    automation_home, monkeypatch
):
    """DB/ref/provenance may commit before the scheduler's authored event."""
    from bin import branch_author

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    first = campaign_automation._claim_repair(seed["run"])["claim"]
    repair_calls = _install_repair_backend(monkeypatch, seed)
    result = branch_author.repair_branch(
        seed["branch_id"],
        backend="command",
        backend_config={},
        workorder_files=["src/", "test/"],
        source_validation_id=first["source_validation_id"],
        author_context={"WORKORDER_REPAIR_ATTEMPT": str(first["attempt_no"])},
    )

    # Simulate process death here: repair_branch committed the new registered
    # head and immutable provenance, but _record_repair_authored never ran.
    assert _repair_states(seed["run"]["id"]) == ["queued", "started"]
    with dbutil.connect() as conn:
        branch = conn.execute(
            "SELECT head_sha FROM fix_branch WHERE id=?", (seed["branch_id"],)
        ).fetchone()
        assert branch["head_sha"] == result["head_sha"]

        conn.execute("BEGIN IMMEDIATE")
        campaign_automation._repair_event(
            conn,
            seed["run"],
            first,
            state="heartbeat",
            detail={"simulated_raw_death_after_authoring_commit": True},
            worker_lease_id=first["worker_lease_id"],
            lease_expires_at=campaign_automation._utc_timestamp(-1),
        )
        conn.commit()

    recovery_calls = []

    def recover_committed_repair(branch_id, **kwargs):
        recovery_calls.append((branch_id, kwargs))
        assert branch_id == seed["branch_id"]
        assert kwargs["source_validation_id"] == seed["validation_id"]
        return {**result, "recovered": True}

    monkeypatch.setattr(branch_author, "repair_branch", recover_committed_repair)
    projection = campaign_automation.work_once(seed["run"]["id"])

    assert projection["status"] == "validating", projection["last_error"]
    assert _repair_states(seed["run"]["id"]) == [
        "queued", "started", "heartbeat", "started", "authored"
    ]
    assert len(repair_calls) == 1
    assert len(recovery_calls) == 1
    assert projection["repair_events"][-1]["detail"]["recovered"] is True


def test_validating_resume_never_advances_tournament(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    monkeypatch.setattr(
        campaign_automation,
        "_resume_validation",
        lambda _run: {"failed": 0, "ready": False},
    )
    from bin import generate_cards

    monkeypatch.setattr(
        generate_cards,
        "advance_round",
        lambda *_args: pytest.fail("validating resume must not advance the tournament"),
    )

    result = campaign_automation.work_once(seed["run"]["id"])
    assert result["status"] == "validating"


@pytest.mark.parametrize("command_failure", [False, True])
def test_repair_infrastructure_exception_recovers_automatically_after_backoff(
    automation_home, monkeypatch, command_failure
):
    from bin import branch_author

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    repair_calls = _install_repair_backend(monkeypatch, seed)
    successful_repair = branch_author.repair_branch
    failures = []

    def transient_repair(*args, **kwargs):
        if not failures:
            failures.append(1)
            error_type = branch_author.CommandExecutionError if command_failure else branch_author.AuthoringError
            raise error_type("backend failed")
        return successful_repair(*args, **kwargs)

    monkeypatch.setattr(branch_author, "repair_branch", transient_repair)
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    run_id = seed["run"]["id"]
    campaign_automation.work_once(run_id)

    delayed = campaign_automation.work_once(run_id)
    assert delayed["status"] == "validating"
    assert delayed["last_error"] == ""
    assert not delayed["repair_worker_active"]
    assert not delayed["repair_backoff_active"]
    assert delayed["repair_events"][-1]["state"] == "heartbeat"
    assert delayed["repair_events"][-1]["detail"] == {
        "classification": "command-error" if command_failure else "infrastructure-error",
        "error": ("CommandExecutionError" if command_failure else "AuthoringError") + ": backend failed",
        "failure_no": 1,
        "max_failures": campaign_automation.MAX_REPAIR_INFRA_FAILURES,
        "retrying": True,
    }

    recovered = campaign_automation.work_once(run_id)
    assert recovered["status"] == "validating"
    assert recovered["repair_events"][-1]["state"] == "authored"
    assert len(repair_calls) == 1
    assert _repair_states(run_id).count("queued") == 1
    assert _repair_states(run_id).count("started") == 2


@pytest.mark.parametrize("command_failure", [False, True])
@pytest.mark.parametrize("targeted", [False, True])
def test_repair_infrastructure_retries_are_bounded_before_blocking(
    automation_home, monkeypatch, command_failure, targeted
):
    from bin import branch_author

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    monkeypatch.setattr(
        branch_author,
        "repair_branch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            (branch_author.CommandExecutionError if command_failure else branch_author.AuthoringError)("persistent backend failure")
        ),
    )
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    run_id = seed["run"]["id"]
    campaign_automation.work_once(run_id)

    for _failure in range(campaign_automation.MAX_REPAIR_INFRA_FAILURES - 1):
        assert campaign_automation.work_once(run_id)["status"] == "validating"
    assert campaign_automation.work_once(run_id)["status"] == "validating"
    blocked = campaign_automation.work_once(run_id)

    assert blocked["status"] == "blocked"
    assert "automatic repair execution retries exhausted" in blocked["last_error"]
    assert any("persistent backend failure" in event["detail"].get("error", "")
               for event in blocked["repair_events"])
    infra_events = [
        event for event in blocked["repair_events"]
        if event["detail"].get("classification") == ("command-error" if command_failure else "infrastructure-error")
    ]
    assert [event["detail"]["failure_no"] for event in infra_events] == [1, 2, 3]
    assert [event["detail"]["retrying"] for event in infra_events] == [
        True, True, False
    ]
    assert _repair_states(run_id).count("started") == 3

    boundary = blocked["repair_events"][-1]["id"]
    if targeted:
        with pytest.raises(ValueError):
            campaign_automation.retry_repair(
                run_id, seed['branch_id'], actor="mallory", reason="Unauthorized",
            )
        with pytest.raises(ValueError, match="no unresolved queued repair"):
            campaign_automation.retry_repair(
                run_id, seed['branch_id'] + 100, actor="alice", reason="Wrong branch",
            )
        held = campaign_automation._try_run_lock(run_id)
        assert held is not None
        with held, pytest.raises(RuntimeError, match="worker is active"):
            campaign_automation.retry_repair(
                run_id, seed['branch_id'], actor="alice", reason="Concurrent worker",
            )
        assert campaign_automation.get_run(run_id)['status'] == 'blocked'
        with dbutil.connect() as conn:
            global_before = campaign_automation._repair_reset_boundary(conn, run_id)
        applied = campaign_automation.retry_repair(
            run_id, seed['branch_id'], actor="alice", reason="Backend failure repaired",
        )
        assert applied['repair_reset_after_event_id'] == boundary
        with dbutil.connect() as conn:
            assert campaign_automation._repair_reset_boundary(conn, run_id) == global_before
            assert campaign_automation._repair_reset_boundary(conn, run_id, seed['branch_id'] + 1) == global_before
            assert campaign_automation._repair_reset_boundary(conn, run_id, seed['branch_id']) == boundary
        with pytest.raises(ValueError, match="blocked run"):
            campaign_automation.retry_repair(
                run_id, seed['branch_id'], actor="alice", reason="Duplicate request",
            )
    else:
        request = campaign_automation.retry(run_id, actor="alice")
        assert request["state"] == "queued"
        assert campaign_automation.get_run(run_id)["status"] == "blocked"
        applied = campaign_automation._consume_retry_request(run_id)
        assert applied["detail"]["repair_reset_after_event_id"] == boundary
    retried = campaign_automation.get_run(run_id)
    assert retried["status"] == "validating"
    fresh = campaign_automation._claim_repair(retried)
    assert fresh["claim"] is not None and fresh["claim"]["attempt_no"] == 1


def test_retry_preserves_terminal_branch_and_resumes_other_infrastructure_failure(
    automation_home, monkeypatch
):
    from bin import branch_author

    seed = _seed_automatic_repair_run(
        automation_home, monkeypatch, max_improvements=2
    )
    refuted_branch_id = _append_refuted_repair_branch(seed, automation_home)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    monkeypatch.setattr(
        branch_author,
        "repair_branch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            branch_author.AuthoringError("independent branch VM transport failure")
        ),
    )
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    run_id = seed["run"]["id"]

    campaign_automation.work_once(run_id)
    for _failure in range(campaign_automation.MAX_REPAIR_INFRA_FAILURES - 1):
        assert campaign_automation.work_once(run_id)["status"] == "validating"
    assert campaign_automation.work_once(run_id)["status"] == "validating"
    blocked = campaign_automation.work_once(run_id)

    assert blocked["status"] == "blocked"
    assert "automatic repair execution retries exhausted" in blocked["last_error"]
    assert any("independent branch VM transport failure" in event["detail"].get("error", "")
               for event in blocked["repair_events"])
    assert {
        event["fix_branch_id"]
        for event in blocked["repair_events"]
        if event["state"] == "refuted"
    } == {refuted_branch_id}

    request = campaign_automation.retry(run_id, actor="alice")
    assert request["state"] == "queued"
    campaign_automation._consume_retry_request(run_id)
    retried = campaign_automation.get_run(run_id)
    assert retried["status"] == "validating"
    fresh = campaign_automation._claim_repair(retried)
    assert fresh["claim"] is not None
    assert fresh["claim"]["fix_branch_id"] == seed["branch_id"]
    assert fresh["claim"]["attempt_no"] == 1
    assert sum(
        event["state"] == "refuted"
        and event["fix_branch_id"] == refuted_branch_id
        for event in campaign_automation.get_run(run_id)["repair_events"]
    ) == 1


def test_blocked_row_without_exact_blocker_cannot_request_retry(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE campaign_automation_run SET status='blocked' WHERE id=?",
            (seed["run"]["id"],),
        )
        conn.commit()

    with pytest.raises(RuntimeError, match="no exact blocking event"):
        campaign_automation.retry(seed["run"]["id"], actor="alice")
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_retry_request"
        ).fetchone()["n"] == 0


def test_repair_ledger_refuses_direct_provenance_and_verdict_forgeries(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    with dbutil.connect() as conn:
        other_branch = int(
            conn.execute(
                "INSERT INTO fix_branch(repo_path,branch_name,base_sha,head_sha,status) "
                "VALUES (?,?,?,?,?)",
                ("/tmp/other", "other", "0" * 40, "9" * 40, "failed"),
            ).lastrowid
        )
        passed_validation = int(
            conn.execute(
                "INSERT INTO fix_branch_validation"
                "(fix_branch_id,tested_sha,passed,log_digest) VALUES (?,?,1,?)",
                (seed["branch_id"], "c" * 40, "c" * 64),
            ).lastrowid
        )
        other_validation = int(
            conn.execute(
                "INSERT INTO fix_branch_validation"
                "(fix_branch_id,tested_sha,passed,log_digest) VALUES (?,?,0,?)",
                (other_branch, "9" * 40, "9" * 64),
            ).lastrowid
        )
        conn.commit()

        sql = (
            "INSERT INTO campaign_automation_repair_event"
            "(run_id,fix_branch_id,source_validation_id,attempt_no,max_attempts,state,"
            "source_sha,source_log_digest,result_validation_id,result_sha,detail_json,"
            "actor,identity_source,source,trace_id,worker_lease_id,lease_expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        valid = [
            seed["run"]["id"], seed["branch_id"], seed["validation_id"], 1, 3,
            "queued", seed["source_sha"], seed["source_log_digest"], None, None,
            "{}", "worker", "systemd:test", "test", seed["run"]["trace_id"],
            None, None,
        ]

        def refused(changes, match):
            values = list(valid)
            for index, value in changes.items():
                values[index] = value
            with pytest.raises(sqlite3.IntegrityError, match=match):
                conn.execute(sql, values)

        refused(
            {1: other_branch},
            "exact failed validation|current branch head",
        )
        refused(
            {1: other_branch, 2: other_validation, 6: "9" * 40, 7: "9" * 64},
            "exact failed validation",
        )
        refused({14: "f" * 32}, "exact failed validation")
        refused(
            {2: passed_validation, 6: "c" * 40, 7: "c" * 64},
            "exact failed validation|current branch head",
        )
        refused(
            {6: "b" * 40},
            "exact failed validation|current branch head",
        )
        refused(
            {7: "b" * 64},
            "exact failed validation|current branch head",
        )
        refused(
            {5: "passed", 8: seed["validation_id"], 9: seed["source_sha"]},
            "exact branch validation",
        )
        refused(
            {5: "failed", 8: passed_validation, 9: "c" * 40},
            "exact branch validation|current branch head",
        )
        refused(
            {5: "failed", 8: other_validation, 9: "9" * 40},
            "exact branch validation|current branch head",
        )
        refused(
            {5: "refuted", 15: "d" * 32, 16: "2999-01-01 00:00:00"},
            "CHECK constraint failed|lost its worker lease",
        )


def test_repair_ledger_is_append_only(automation_home, monkeypatch):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    result = _reused_source_failure(seed)
    campaign_automation._queue_repair(seed["run"], seed["branch_id"], result)
    with dbutil.connect() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE campaign_automation_repair_event SET state='refuted'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM campaign_automation_repair_event")


def test_repair_heartbeat_context_starts_and_joins_exactly_once(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    claim = campaign_automation._claim_repair(seed["run"])["claim"]

    with campaign_automation._repair_heartbeats(seed["run"], claim):
        pass

    assert _repair_states(seed["run"]["id"]) == ["queued", "started"]


def test_stale_repair_owner_cannot_author_or_refute_after_lease_recovery(
    automation_home, monkeypatch
):
    from bin import branch_author

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    stale = campaign_automation._claim_repair(seed["run"])["claim"]
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    assert campaign_automation._expire_repair_lease(
        seed["run"], stale, RuntimeError("lost worker")
    ) == "retry"
    replacement = campaign_automation._claim_repair(seed["run"])["claim"]
    assert replacement["worker_lease_id"] != stale["worker_lease_id"]

    with pytest.raises(sqlite3.IntegrityError, match="lost its worker lease"):
        campaign_automation._record_repair_refuted(
            seed["run"], stale, "stale worker refusal"
        )

    _install_repair_backend(monkeypatch, seed)
    result = branch_author.repair_branch(
        seed["branch_id"],
        backend="command",
        backend_config={},
        workorder_files=["src/", "test/"],
        source_validation_id=stale["source_validation_id"],
        author_context={"WORKORDER_REPAIR_ATTEMPT": str(stale["attempt_no"])},
    )
    with pytest.raises(sqlite3.IntegrityError, match="lost its worker lease"):
        campaign_automation._record_repair_authored(seed["run"], stale, result)


def test_repeated_raw_worker_death_consumes_bounded_claim_budget(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)

    for failure_no in range(1, campaign_automation.MAX_REPAIR_INFRA_FAILURES + 1):
        claimed = campaign_automation._claim_repair(seed["run"])
        assert claimed["claim"] is not None
        claim = claimed["claim"]
        with dbutil.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            campaign_automation._repair_event(
                conn,
                seed["run"],
                claim,
                state="heartbeat",
                detail={"simulated_raw_worker_death": failure_no},
                worker_lease_id=claim["worker_lease_id"],
                lease_expires_at=campaign_automation._utc_timestamp(-1),
            )
            conn.commit()

    exhausted = campaign_automation._claim_repair(seed["run"])
    assert exhausted["claim"] is None
    assert exhausted["infra_exhausted"]
    events = campaign_automation.get_run(seed["run"]["id"])["repair_events"]
    assert sum(event["state"] == "started" for event in events) == 3
    assert events[-1]["detail"] == {
        "classification": "infrastructure-error",
        "error": "repair worker lease expired repeatedly",
        "failure_no": 3,
        "max_failures": 3,
        "retrying": False,
    }


@pytest.mark.parametrize("command_failure", [False, True])
def test_raw_worker_death_and_reported_failures_share_claim_budget(
    automation_home, monkeypatch, command_failure
):
    from bin.branch_author import CommandExecutionError

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    claim = campaign_automation._claim_repair(seed["run"])["claim"]
    with dbutil.connect() as conn:
        campaign_automation._repair_event(
            conn, seed["run"], claim, state="heartbeat",
            detail={"simulated_raw_worker_death": True},
            worker_lease_id=claim["worker_lease_id"],
            lease_expires_at=campaign_automation._utc_timestamp(-1),
        )
        conn.commit()
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "0")
    error = (CommandExecutionError if command_failure else RuntimeError)(
        "actual final failure"
    )
    for failure_no in range(2, campaign_automation.MAX_REPAIR_INFRA_FAILURES + 1):
        claim = campaign_automation._claim_repair(seed["run"])["claim"]
        assert claim is not None
        outcome = campaign_automation._expire_repair_lease(seed["run"], claim, error)
        assert outcome == ("exhausted" if failure_no == 3 else "retry")
        event = campaign_automation.get_run(seed["run"]["id"])["repair_events"][-1]
        assert event["detail"]["failure_no"] == failure_no
        assert event["detail"]["retrying"] == (failure_no < 3)
    boundary = event["id"]
    assert campaign_automation._claim_repair(seed["run"])["infra_exhausted"]
    event = campaign_automation.get_run(seed["run"]["id"])["repair_events"][-1]
    assert event["id"] == boundary
    assert "actual final failure" in event["detail"]["error"]


def test_infrastructure_backoff_is_not_reported_as_a_live_worker(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)
    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    claim = campaign_automation._claim_repair(seed["run"])["claim"]
    monkeypatch.setenv("CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS", "30")
    assert campaign_automation._expire_repair_lease(
        seed["run"], claim, RuntimeError("temporary outage")
    ) == "retry"

    projection = campaign_automation.get_run(seed["run"]["id"])
    assert not projection["repair_worker_active"]
    assert projection["repair_backoff_active"]
    claim_projection = campaign_automation._claim_repair(seed["run"])
    assert not claim_projection["worker_active"]
    assert claim_projection["backoff_active"]


def test_queue_rebinds_to_latest_failed_validation_for_the_same_head(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    newer_digest = "d" * 64
    with dbutil.connect() as conn:
        newer_validation_id = int(
            conn.execute(
                "INSERT INTO fix_branch_validation"
                "(fix_branch_id,tested_sha,green_cmd,passed,log_digest,"
                "environment_digest,environment_json) VALUES (?,?,?,?,?,?,?)",
                (
                    seed["branch_id"], seed["source_sha"], '["true"]', 0,
                    newer_digest, seed["environment_digest"],
                    seed["environment_json"],
                ),
            ).lastrowid
        )
        conn.commit()
    stale_result = _reused_source_failure(seed)

    assert campaign_automation._queue_repair(
        seed["run"], seed["branch_id"], stale_result
    )
    queued = campaign_automation.get_run(seed["run"]["id"])["repair_events"][0]
    assert queued["source_validation_id"] == newer_validation_id
    assert queued["source_log_digest"] == newer_digest
    assert queued["detail"]["superseded_validation_id"] == seed["validation_id"]


def test_repair_event_is_the_durable_observation_source(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _reused_source_failure(seed)

    assert campaign_automation._queue_repair(seed["run"], seed["branch_id"], source)
    projection = campaign_automation.get_run(seed["run"]["id"])
    assert _repair_states(seed["run"]["id"]) == ["queued"]
    assert projection["events"][-1]["detail"]["event"] == "repair_queued"
    assert _automation_event_names(seed["run"]["id"])[-1] == "repair_queued"


def test_current_schema_read_never_replays_trigger_ddl(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    calls = []

    def unexpected_migration(_conn, _script):
        calls.append(1)
        pytest.fail("get_run replayed current schema DDL")

    monkeypatch.setattr(
        campaign_automation, "_execute_schema_script", unexpected_migration
    )
    projection = campaign_automation.get_run(seed["run"]["id"])

    assert projection["id"] == seed["run"]["id"]
    assert calls == []


def test_interrupted_trigger_replacement_rolls_back_as_one_migration(
    automation_home, monkeypatch
):
    _seed_automatic_repair_run(automation_home, monkeypatch)
    trigger_name = "campaign_automation_repair_head_integrity"
    with dbutil.connect() as conn:
        original = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger_name,),
        ).fetchone()["sql"]
        conn.execute(
            "DELETE FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        )
        conn.commit()

    def interrupted_migration(conn, _script):
        conn.execute(f"DROP TRIGGER {trigger_name}")
        raise RuntimeError("simulated migration interruption after trigger drop")

    monkeypatch.setattr(
        campaign_automation, "_execute_schema_script", interrupted_migration
    )
    with pytest.raises(RuntimeError, match="simulated migration interruption"):
        campaign_automation.init()

    with dbutil.connect() as conn:
        restored = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger_name,),
        ).fetchone()
        version = conn.execute(
            "SELECT version FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        ).fetchone()
    assert restored is not None
    assert restored["sql"] == original
    assert version is None


def test_trigger_migration_is_invisible_and_serialized_against_writers(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    trigger_name = "campaign_automation_repair_head_integrity"
    source = {
        "fix_branch_id": seed["branch_id"],
        "source_validation_id": seed["validation_id"],
        "attempt_no": 1,
        "max_attempts": campaign_automation.MAX_REPAIR_ATTEMPTS,
        "source_sha": seed["source_sha"],
        "source_log_digest": seed["source_log_digest"],
    }
    with dbutil.connect() as conn:
        # The source evidence remains valid, but the head rule must reject a
        # queued event after this direct simulated external head advance.
        conn.execute(
            "UPDATE fix_branch SET head_sha=? WHERE id=?",
            ("b" * 40, seed["branch_id"]),
        )
        conn.execute(
            "DELETE FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        )
        conn.commit()

    real_execute = campaign_automation._execute_schema_script
    trigger_dropped = threading.Event()
    release_migration = threading.Event()
    writer_started = threading.Event()
    writer_done = threading.Event()
    migration_errors = []
    writer_errors = []

    def paused_migration(conn, script):
        if script != campaign_automation._DDL:
            real_execute(conn, script)
            return
        conn.execute(f"DROP TRIGGER {trigger_name}")
        trigger_dropped.set()
        if not release_migration.wait(timeout=5):
            raise RuntimeError("test did not release paused schema migration")
        real_execute(conn, script)

    def migrate():
        try:
            campaign_automation.init()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            migration_errors.append(exc)

    def write_invalid_event():
        try:
            with dbutil.connect() as conn:
                writer_started.set()
                conn.execute("BEGIN IMMEDIATE")
                campaign_automation._repair_event(
                    conn,
                    seed["run"],
                    source,
                    state="queued",
                )
                conn.commit()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            writer_errors.append(exc)
        finally:
            writer_done.set()

    monkeypatch.setattr(
        campaign_automation, "_execute_schema_script", paused_migration
    )
    migrator = threading.Thread(target=migrate, daemon=True)
    writer = threading.Thread(target=write_invalid_event, daemon=True)
    migrator.start()
    try:
        assert trigger_dropped.wait(timeout=5)
        # An independent reader still sees the pre-migration schema.  The
        # uncommitted DROP is never a database-visible integrity gap.
        with dbutil.connect(readonly=True) as conn:
            visible = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                (trigger_name,),
            ).fetchone()
        assert visible is not None

        writer.start()
        assert writer_started.wait(timeout=5)
        assert not writer_done.wait(timeout=0.2)
    finally:
        release_migration.set()
        migrator.join(timeout=10)
        writer.join(timeout=10)

    assert not migrator.is_alive()
    assert not writer.is_alive()
    assert migration_errors == []
    assert len(writer_errors) == 1
    assert isinstance(writer_errors[0], sqlite3.IntegrityError)
    assert "current branch head" in str(writer_errors[0])
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM campaign_automation_repair_event"
        ).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT version FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        ).fetchone()["version"] == campaign_automation._SCHEMA_VERSION


def test_validation_contract_binds_once_and_ignores_later_environment_drift(
    automation_home, monkeypatch
):
    run = _enqueue()
    _worker_env(monkeypatch, automation_home, commands='["first-check"]')
    first = campaign_automation._validation_settings(run)

    monkeypatch.setenv("CAMPAIGN_WORKER_REPO", "/tmp/a-different-worker")
    monkeypatch.setenv("CAMPAIGN_VALIDATION_COMMANDS", '["different-check"]')
    monkeypatch.setenv(
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
        json.dumps(_validation_environment("b"), separators=(",", ":")),
    )
    second = campaign_automation._validation_settings(run)

    assert second == first
    with dbutil.connect() as conn:
        row = conn.execute(
            "SELECT * FROM campaign_automation_validation_contract WHERE run_id=?",
            (run["id"],),
        ).fetchone()
        assert row["environment_digest"] == first["environment_digest"]
        assert json.loads(row["commands_json"]) == ["first-check"]
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE campaign_automation_validation_contract SET repo_path='changed'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM campaign_automation_validation_contract")


def test_validation_contract_refuses_forged_non_string_commands(
    automation_home, monkeypatch
):
    from bin import deterministic_checks

    run = _enqueue()
    commands = [1]
    digest, payload, _environment = deterministic_checks.environment_fingerprint(
        commands, _validation_environment()
    )
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_validation_contract"
            "(run_id,repo_path,commands_json,environment_digest,environment_json) "
            "VALUES (?,?,?,?,?)",
            (run["id"], "/tmp/worker", "[1]", digest, payload),
        )
        conn.commit()

    with pytest.raises(RuntimeError, match="commands are not canonical"):
        campaign_automation._validation_settings(run)


def _canonical_authored_dispatch(automation_home, run, entry):
    """Create one authored dispatch only through the production provenance path."""
    from bin import branch_author, dispatch
    from tests.test_fix_branches import _commit, _make_repo

    root = automation_home / f"canonical-author-{run['id']}-{entry.rank}-{entry.key[:8]}"
    root.mkdir()
    repo = _make_repo(root)
    (repo / "src").mkdir()
    _commit(repo, "src/base.txt", "base\n", "test: add scoped source")
    branch_name = f"campaign/test-{run['id']}-{entry.rank}-{entry.key[:8]}"
    with dbutil.connect() as conn:
        dispatch_id = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                "rounds,work_type,destination,outcome,workorder_ref,branch_name,detail) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], entry.key, entry.item_id,
                    entry.standing.pool_id, entry.rank, entry.points, entry.played,
                    entry.standing.rounds, entry.work_type, entry.destination,
                    dispatch.OUTCOME_CLAIMED, entry.item_id, branch_name,
                    "canonical authored-dispatch fixture claim",
                ),
            ).lastrowid
        )
        conn.commit()
    authored = branch_author.author_branch(
        str(repo),
        base_ref="main",
        branch_name=branch_name,
        backend="fixture",
        backend_config={
            "files": {"src/improvement.txt": "candidate\n"},
            "label": "canonical authored-dispatch fixture",
        },
        workorder_files=entry.workorder_files,
        workorder_ref=entry.item_id,
        work_type=entry.work_type,
        allow_unresolved=True,
        author_context=dispatch.author_context_for(
            entry, domain_name=run["domain_name"], dispatch_id=dispatch_id
        ),
    )
    dispatch._resolve(
        dispatch_id,
        outcome=dispatch.OUTCOME_AUTHORED,
        branch_name=branch_name,
        fix_branch_id=authored["fix_branch_id"],
        authoring_id=authored["authoring_id"],
        author_attempt_id=authored["author_attempt_id"],
        author_attempt_ordinal=authored["author_attempt_ordinal"],
        author_dispatch_id=authored["author_dispatch_id"],
        author_context_digest=authored["author_context_digest"],
        detail="canonical authored-dispatch fixture result",
    )
    return dispatch_id


def test_dispatch_bindings_append_attempts_and_project_latest_bound_row(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(
        1, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    campaign_automation._record_selection(run, [entry])
    with dbutil.connect() as conn:
        failed_id = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                "rounds,work_type,destination,outcome,workorder_ref,detail) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], entry.key, entry.item_id,
                    entry.standing.pool_id, entry.rank, entry.points, entry.played,
                    entry.standing.rounds, entry.work_type, entry.destination,
                    dispatch.OUTCOME_FAILED, entry.item_id, "first attempt failed",
                ),
            ).lastrowid
        )
        conn.commit()
    authored_id = _canonical_authored_dispatch(automation_home, run, entry)

    campaign_automation._record_dispatch_bindings(
        run,
        [SimpleNamespace(
            key=entry.key, item_id=entry.item_id, dispatch_id=failed_id,
            outcome=dispatch.OUTCOME_FAILED,
        )],
    )
    campaign_automation._record_dispatch_bindings(
        run,
        [SimpleNamespace(
            key=entry.key, item_id=entry.item_id, dispatch_id=authored_id,
            outcome=dispatch.OUTCOME_AUTHORED,
        )],
    )

    rows = campaign_automation._selected_dispatch_rows(run, dispatch)
    assert [row["id"] for row in rows] == [authored_id]
    with dbutil.connect() as conn:
        bound = conn.execute(
            "SELECT dispatch_id FROM campaign_automation_dispatch "
            "WHERE run_id=? ORDER BY id", (run["id"],)
        ).fetchall()
    assert [row["dispatch_id"] for row in bound][-2:] == [failed_id, authored_id]


def test_same_dispatch_can_be_bound_to_two_distinct_runs(
    automation_home, monkeypatch
):
    from bin import dispatch

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    first_run = seed["run"]
    with dbutil.connect() as conn:
        dispatch_id = int(
            conn.execute(
                "SELECT dispatch_id FROM campaign_automation_dispatch "
                "WHERE run_id=? ORDER BY id LIMIT 1", (first_run["id"],)
            ).fetchone()["dispatch_id"]
        )
        conn.execute(
            "UPDATE campaign_automation_run SET status='complete' WHERE id=?",
            (first_run["id"],),
        )
        conn.commit()
    second_run = _enqueue()
    matching_entry = _entry(
        1, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    campaign_automation._record_selection(second_run, [matching_entry])
    campaign_automation._record_dispatch_bindings(
        second_run,
        [SimpleNamespace(
            key="2" * 64, item_id="item-1", dispatch_id=dispatch_id,
            outcome=dispatch.OUTCOME_ALREADY_DISPATCHED,
        )],
    )

    with dbutil.connect() as conn:
        bindings = conn.execute(
            "SELECT run_id,dispatch_id FROM campaign_automation_dispatch "
            "WHERE dispatch_id=? ORDER BY run_id", (dispatch_id,)
        ).fetchall()
    assert [(row["run_id"], row["dispatch_id"]) for row in bindings] == [
        (first_run["id"], dispatch_id), (second_run["id"], dispatch_id)
    ]


def test_legacy_run_binds_one_exact_dispatch_and_never_follows_a_later_row(
    automation_home, monkeypatch
):
    from bin import dispatch

    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    run = seed["run"]
    with dbutil.connect() as conn:
        _original = int(
            conn.execute(
                "SELECT dispatch_id FROM campaign_automation_dispatch WHERE run_id=?",
                (run["id"],),
            ).fetchone()["dispatch_id"]
        )
        # Simulate a pre-migration run by rebuilding only its derived binding table.
        conn.execute("DROP TRIGGER campaign_automation_dispatch_no_delete")
        conn.execute(
            "DELETE FROM campaign_automation_dispatch WHERE run_id=?", (run["id"],)
        )
        conn.executescript(
            "CREATE TRIGGER campaign_automation_dispatch_no_delete "
            "BEFORE DELETE ON campaign_automation_dispatch BEGIN SELECT "
            "RAISE(ABORT, 'campaign automation dispatch bindings are append-only'); END;"
        )
        _failed = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,destination,"
                "outcome,workorder_ref,detail) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], "5" * 64, "item-1", "pool-1", 1,
                    dispatch.DEST_BRANCH_AUTHOR, dispatch.OUTCOME_FAILED,
                    "item-1", "legacy repair dispatch failed",
                ),
            ).lastrowid
        )
        conn.commit()
    legacy_entry = _entry(
        1, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    legacy_entry.key = "6" * 64
    authored = _canonical_authored_dispatch(automation_home, run, legacy_entry)

    # No legacy row proves which automation run caused it.  Recency is not
    # provenance, so recovery must leave every plausible row unbound.
    rows = campaign_automation._selected_dispatch_rows(run, dispatch)
    assert rows == []
    with dbutil.connect() as conn:
        migrated = conn.execute(
            "SELECT dispatch_id FROM campaign_automation_dispatch "
            "WHERE run_id=? ORDER BY id", (run["id"],)
        ).fetchall()
    assert migrated == []
    with dbutil.connect() as conn:
        later = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,destination,"
                "outcome,workorder_ref,detail) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], "7" * 64, "item-1", "pool-1", 1,
                    dispatch.DEST_BRANCH_AUTHOR, dispatch.OUTCOME_FAILED,
                    "item-1", "later unrelated row",
                ),
            ).lastrowid
        )
        conn.commit()
    assert later > authored
    assert campaign_automation._selected_dispatch_rows(run, dispatch) == []


def test_v1_database_migrates_scheduler_tables_atomically(automation_home):
    campaign_automation.init()
    with dbutil.connect() as conn:
        conn.execute("DROP TABLE campaign_automation_dispatch_attempt_event")
        conn.execute("DROP TABLE campaign_automation_dispatch_intent")
        conn.execute("DROP TABLE campaign_automation_worker_lease_event")
        conn.execute("DROP TABLE campaign_automation_selection_snapshot")
        conn.execute(
            "UPDATE campaign_automation_schema_version SET version=1 "
            "WHERE component='campaign_automation'"
        )
        conn.commit()

    campaign_automation.init()

    with dbutil.connect() as conn:
        names = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name LIKE 'campaign_automation_%'"
            ).fetchall()
        }
        version = conn.execute(
            "SELECT version FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        ).fetchone()["version"]
    assert version == 10
    assert {
        "campaign_automation_dispatch_attempt_event",
        "campaign_automation_retry_request",
        "campaign_automation_retry_event",
        "campaign_automation_dispatch_intent",
        "campaign_automation_worker_lease_event",
        "campaign_automation_selection_snapshot",
        "campaign_automation_selection_resolution",
    } <= names


def test_interrupted_v3_snapshot_migration_restores_v2_trigger_atomically(
    automation_home, monkeypatch
):
    campaign_automation.init()
    trigger_name = "campaign_automation_dispatch_integrity"
    intent_trigger = "campaign_automation_dispatch_intent_selection"
    with dbutil.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"DROP TRIGGER {trigger_name}")
        conn.execute(f"DROP TRIGGER {intent_trigger}")
        conn.execute("DROP TABLE campaign_automation_selection_snapshot")
        campaign_automation._execute_schema_script(conn, campaign_automation._DDL)
        campaign_automation._execute_schema_script(
            conn, campaign_automation._SCHEDULER_DDL
        )
        conn.execute(
            "UPDATE campaign_automation_schema_version SET version=2 "
            "WHERE component='campaign_automation'"
        )
        conn.commit()
    with dbutil.connect() as conn:
        old_trigger = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger_name,),
        ).fetchone()["sql"]

    real_execute = campaign_automation._execute_schema_script

    def interrupted(conn, script):
        if script != campaign_automation._SELECTION_SNAPSHOT_DDL:
            return real_execute(conn, script)
        conn.execute(f"DROP TRIGGER {trigger_name}")
        conn.execute("CREATE TABLE v3_uncommitted_marker(value INTEGER)")
        raise RuntimeError("simulated v3 migration interruption")

    monkeypatch.setattr(campaign_automation, "_execute_schema_script", interrupted)
    with pytest.raises(RuntimeError, match="simulated v3 migration interruption"):
        campaign_automation.init()

    with dbutil.connect() as conn:
        version = conn.execute(
            "SELECT version FROM campaign_automation_schema_version "
            "WHERE component='campaign_automation'"
        ).fetchone()["version"]
        restored = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger_name,),
        ).fetchone()
        snapshot = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='campaign_automation_selection_snapshot'"
        ).fetchone()
        marker = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='v3_uncommitted_marker'"
        ).fetchone()
    assert version == 2
    assert restored is not None and restored["sql"] == old_trigger
    assert snapshot is None
    assert marker is None


def test_stale_run_owner_is_fenced_before_status_mutation(automation_home):
    run = _enqueue()
    stale = campaign_automation._claim_run_lease(run["id"])
    assert stale is not None
    campaign_automation._ACTIVE_RUN_LEASE.claim = stale
    successor = "f" * 32
    try:
        with dbutil.connect() as conn:
            conn.execute(
                "INSERT INTO campaign_automation_worker_lease_event"
                "(run_id,lease_id,state,lease_expires_at,recovered_from,actor,source) "
                "VALUES (?,?,'claimed',?,?,?,?)",
                (
                    run["id"], successor,
                    campaign_automation._utc_timestamp(120), stale["lease_id"],
                    campaign_automation.WORKER_ACTOR, "test:recovered-worker",
                ),
            )
            conn.commit()

        with pytest.raises(campaign_automation.RunLeaseLost):
            campaign_automation._set_status(run["id"], "generating", detail={})
        projection = campaign_automation.get_run(run["id"])
        assert projection["status"] == "queued"
        assert [event["status"] for event in projection["events"]] == ["queued"]
    finally:
        campaign_automation._ACTIVE_RUN_LEASE.claim = None
        campaign_automation._release_run_lease(stale)


def _enqueue_extra_campaign(name):
    campaigns.create_campaign(
        project="js-sdk-toolchain",
        name=name,
        kind="featuresweep",
        objective="scheduler fairness",
        base_commit="abc123",
    )
    campaign_loop.add_member(name, "alice", role="owner", actor="alice")
    return campaign_automation.enqueue(name, max_improvements=1, actor="alice")


def test_worker_skips_paused_runs_then_reawakens_resolved_human_run(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    first = _enqueue()
    ready = _enqueue_extra_campaign("js-sdk-ready")
    later = _enqueue_extra_campaign("js-sdk-later")
    with dbutil.connect() as conn:
        human_cfg = conn.execute(
            "SELECT id FROM job_configuration "
            "WHERE rater_type='human' AND status='active' ORDER BY id LIMIT 1"
        ).fetchone()["id"]
        pending_id = conn.execute(
            "INSERT INTO pending_judgement"
            "(config_id,tournament_db_path,match_id,trace_payload,domain_id) "
            "VALUES (?,?,?,?,?)",
            (human_cfg, "/tmp/fairness.db", 1, "{}", first["domain_id"]),
        ).lastrowid
        conn.execute(
            "UPDATE campaign_automation_run SET status='waiting_human' WHERE id=?",
            (first["id"],),
        )
        conn.execute(
            "UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?",
            (ready["id"],),
        )
        conn.commit()

    seen = []
    monkeypatch.setattr(
        campaign_automation,
        "_work_once_owned",
        lambda run_id: seen.append(run_id) or campaign_automation.get_run(run_id),
    )
    result = campaign_automation.work_once()
    assert result["id"] == later["id"]
    assert seen == [later["id"]]

    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE pending_judgement SET status='done',completed_at=datetime('now') "
            "WHERE id=?",
            (pending_id,),
        )
        conn.commit()
    result = campaign_automation.work_once()
    assert result["id"] == first["id"]
    assert seen == [later["id"], first["id"]]


def test_dispatch_backoff_does_not_starve_later_run(
    automation_home, monkeypatch
):
    first = _enqueue()
    later = _enqueue_extra_campaign("js-sdk-backoff-later")
    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE campaign_automation_run SET status='validating' WHERE id=?",
            (first["id"],),
        )
        conn.commit()
    seen = []
    monkeypatch.setattr(
        campaign_automation,
        "_work_once_owned",
        lambda run_id: seen.append(run_id) or campaign_automation.get_run(run_id),
    )
    monkeypatch.setattr(
        campaign_automation,
        "_run_waiting_on_backoff",
        lambda run_id: run_id == first["id"],
    )

    result = campaign_automation.work_once()

    assert result["id"] == later["id"]
    assert seen == [first["id"], later["id"]]


def test_failed_dispatch_is_reconciled_once_after_scheduler_crash(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue()
    entry = _entry(
        1, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    campaign_automation._record_selection(run, [entry])
    with dbutil.connect() as conn:
        dispatch_id = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                "rounds,work_type,destination,outcome,workorder_ref,detail) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], entry.key, entry.item_id,
                    entry.standing.pool_id, entry.rank, entry.points, entry.played,
                    entry.standing.rounds, entry.work_type, entry.destination,
                    dispatch.OUTCOME_FAILED, entry.item_id, "virtiofsd failed",
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_automation_dispatch(run_id,item_id,dispatch_id) "
            "VALUES (?,?,?)",
            (run["id"], entry.item_id, dispatch_id),
        )
        conn.commit()

    campaign_automation._reconcile_dispatch_failures(run, dispatch)
    campaign_automation._reconcile_dispatch_failures(run, dispatch)

    with dbutil.connect() as conn:
        attempts = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM campaign_automation_dispatch_attempt_event "
                "WHERE run_id=? AND dispatch_id=?",
                (run["id"], dispatch_id),
            ).fetchall()
        ]
    assert len(attempts) == 1
    assert attempts[0]["attempt_no"] == 1
    assert attempts[0]["state"] == "failed"
    assert attempts[0]["detail"] == "virtiofsd failed"
    assert attempts[0]["retry_after"] > campaign_automation._utc_timestamp()
def test_three_dispatch_failures_route_once_without_relay_or_fourth_vm(
    automation_home, monkeypatch
):
    from bin import dispatch

    dispatch.init()
    run = _enqueue(2)
    entry = _entry(
        1, work_type="bug-fix", files=["src/", "test/"], points=3
    )
    pending_entry = _entry(2, work_type="bug-fix", files=["src/"], points=2)
    campaign_automation._record_selection(run, [entry, pending_entry])
    campaign_automation._record_dispatch_intents(
        run, [entry], dispatch, "campaign/js-sdk-improvements"
    )
    failed_ids = []
    for attempt in range(1, 4):
        with dbutil.connect() as conn:
            dispatch_id = int(
                conn.execute(
                    "INSERT INTO work_dispatch"
                    "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                    "rounds,work_type,destination,outcome,workorder_ref,branch_name,detail) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run["domain_id"], entry.key, entry.item_id,
                        entry.standing.pool_id, entry.rank, entry.points, entry.played,
                        entry.standing.rounds, entry.work_type, entry.destination,
                        dispatch.OUTCOME_FAILED, entry.item_id,
                        f"campaign/js-sdk-improvements/d{run['domain_id']}-{entry.key[:12]}",
                        f"VM failure {attempt}",
                    ),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO campaign_automation_dispatch(run_id,item_id,dispatch_id) "
                "VALUES (?,?,?)",
                (run["id"], entry.item_id, dispatch_id),
            )
            conn.commit()
        failed_ids.append(dispatch_id)
        campaign_automation._reconcile_dispatch_failures(run, dispatch)

    # Resume can contain another selected item while this exhausted item is absent.
    campaign_automation._route_exhausted_dispatches(
        run, [pending_entry], repo_path="/pinned/repo"
    )
    campaign_automation._route_exhausted_dispatches(
        run, [], repo_path="/pinned/repo"
    )
    with dbutil.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM work_type_refusal").fetchone()[0] == 0

    campaign_automation._route_exhausted_dispatches(
        run, [entry], repo_path="/pinned/repo"
    )
    campaign_automation._route_exhausted_dispatches(
        run, [entry], repo_path="/pinned/repo"
    )
    relay_calls = []
    monkeypatch.setattr(
        campaign_automation,
        "_relay_preflight",
        lambda: relay_calls.append(1) or (_ for _ in ()).throw(
            RuntimeError("relay unavailable")
        ),
    )

    def route_human(_domain, entries, **kwargs):
        assert entries == [entry]
        with dbutil.connect() as conn:
            refusal = conn.execute(
                "SELECT id FROM work_type_refusal WHERE workorder_ref=?",
                (entry.item_id,),
            ).fetchone()
            dispatch_id = int(
                conn.execute(
                    "INSERT INTO work_dispatch"
                    "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                    "rounds,work_type,destination,outcome,workorder_ref,refusal_id,detail) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run["domain_id"], entry.key, entry.item_id,
                        entry.standing.pool_id, entry.rank, entry.points, entry.played,
                        entry.standing.rounds, entry.work_type,
                        entry.destination, dispatch.OUTCOME_ROUTED_TO_HUMAN,
                        entry.item_id, refusal["id"], "bounded failures",
                    ),
                ).lastrowid
            )
            conn.commit()
        kwargs["on_dispatch"](entry, dispatch_id, "claimed")
        return [
            SimpleNamespace(
                item_id=entry.item_id,
                dispatch_id=dispatch_id,
                outcome=dispatch.OUTCOME_ROUTED_TO_HUMAN,
                detail="bounded failures",
            )
        ]

    monkeypatch.setattr(dispatch, "dispatch_selected", route_human)
    records = campaign_automation._dispatch_exact(
        run, {"repo_path": "/pinned/repo"}, [entry]
    )
    outcome = campaign_automation._outcome_projection(
        run,
        dispatch,
        records=records,
        environment_digest="a" * 64,
    )

    assert relay_calls == []
    assert outcome["human_queue"] == 1
    assert outcome["ready"] is False
    with dbutil.connect() as conn:
        attempts = conn.execute(
            "SELECT dispatch_id,attempt_no,state FROM "
            "campaign_automation_dispatch_attempt_event WHERE run_id=? ORDER BY id",
            (run["id"],),
        ).fetchall()
        refusals = conn.execute(
            "SELECT * FROM work_type_refusal WHERE workorder_ref=?",
            (entry.item_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT detail_json,actor,identity_source,source,trace_id "
            "FROM campaign_automation_event WHERE run_id=? "
            "AND json_extract(detail_json,'$.event')='dispatch_exhausted_refusal'",
            (run["id"],),
        ).fetchall()
    assert [(row["dispatch_id"], row["attempt_no"], row["state"]) for row in attempts] == [
        (failed_ids[0], 1, "failed"),
        (failed_ids[1], 2, "failed"),
        (failed_ids[2], 3, "exhausted"),
    ]
    assert len(refusals) == 1
    assert refusals[0]["repo_path"] == "/pinned/repo"
    assert len(events) == 1
    detail = json.loads(events[0]["detail_json"])
    assert detail["refusal_id"] == refusals[0]["id"]
    assert detail["dispatch_id"] == failed_ids[-1]
    assert events[0]["actor"] == campaign_automation.WORKER_ACTOR
    assert events[0]["identity_source"] == campaign_automation.WORKER_IDENTITY_SOURCE
    assert events[0]["trace_id"] == run["trace_id"]

def test_runtime_drift_blocks_until_owner_retry_appends_revision_two(
    automation_home, monkeypatch
):
    run = _enqueue()
    _worker_env(monkeypatch, automation_home)
    original = campaign_automation._validation_settings(run)
    replacement_environment = _validation_environment("b")
    monkeypatch.setenv("CAMPAIGN_WORKER_REPO", "/nix/store/" + "b" * 32 + "-repo")
    monkeypatch.setenv(
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
        json.dumps(replacement_environment, separators=(",", ":")),
    )
    campaign_automation._set_status(
        run["id"],
        "blocked",
        error=(
            "RuntimeError: validation runtime source mismatch: expected old, "
            "executing new"
        ),
    )

    # Merely restarting on new code continues to load revision 1 and cannot
    # silently reinterpret an old verdict under the new Python driver.
    still_original = campaign_automation._validation_settings(
        campaign_automation.get_run(run["id"])
    )
    assert still_original["environment_digest"] == original["environment_digest"]
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "campaign_automation_validation_contract_revision WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"] == 0

    campaign_loop.add_member(
        "js-sdk-improvements", "bob", role="viewer", actor="alice"
    )
    monkeypatch.setenv("DT_OPERATOR", "bob")
    with pytest.raises(ValueError, match="owner or editor"):
        campaign_automation.retry(run["id"], actor="bob")
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "campaign_automation_validation_contract_revision WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"] == 0

    monkeypatch.setenv("DT_OPERATOR", "alice")
    request = campaign_automation.retry(
        run["id"], actor="alice", source="test:runtime-rebind"
    )

    assert request["state"] == "queued"
    assert campaign_automation.get_run(run["id"])["status"] == "blocked"
    applied = campaign_automation._consume_retry_request(run["id"])
    assert applied["state"] == "applied"
    retried = campaign_automation.get_run(run["id"])
    assert retried["status"] == "queued"
    current = campaign_automation._validation_settings(retried)
    assert current["environment_digest"] != original["environment_digest"]
    assert current["environment"]["runtime_source"] == replacement_environment["runtime_source"]
    with dbutil.connect() as conn:
        base = conn.execute(
            "SELECT environment_digest FROM campaign_automation_validation_contract "
            "WHERE run_id=?",
            (run["id"],),
        ).fetchone()
        revisions = conn.execute(
            "SELECT * FROM campaign_automation_validation_contract_revision "
            "WHERE run_id=? ORDER BY revision_no",
            (run["id"],),
        ).fetchall()
        revision_events = conn.execute(
            "SELECT * FROM campaign_automation_event WHERE run_id=? "
            "AND json_extract(detail_json,'$.event')='validation_contract_revised'",
            (run["id"],),
        ).fetchall()
    assert base["environment_digest"] == original["environment_digest"]
    assert len(revisions) == 1
    assert revisions[0]["revision_no"] == 2
    assert revisions[0]["prior_environment_digest"] == original["environment_digest"]
    assert revisions[0]["actor"] == "alice"
    assert revisions[0]["identity_source"] == "test-session"
    assert revisions[0]["source"] == "test:runtime-rebind"
    assert revisions[0]["trace_id"] == run["trace_id"]
    assert len(revision_events) == 1

def test_stale_worker_cannot_record_validation_after_external_work(
    automation_home, monkeypatch
):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    run_id = seed["run"]["id"]
    callbacks = []

    def stale_validate(_branch_id, **kwargs):
        callback = kwargs["before_record_locked"]
        callbacks.append(callback)
        active = campaign_automation._ACTIVE_RUN_LEASE.claim
        with dbutil.connect() as conn:
            conn.execute(
                "INSERT INTO campaign_automation_worker_lease_event"
                "(run_id,lease_id,state,lease_expires_at,recovered_from,actor,source) "
                "VALUES (?,?,'claimed',?,?,?,?)",
                (
                    run_id, "e" * 32,
                    campaign_automation._utc_timestamp(120), active["lease_id"],
                    campaign_automation.WORKER_ACTOR, "test:replacement-after-vm",
                ),
            )
            conn.commit()
        with dbutil.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            callback(conn)
            pytest.fail("stale callback should have fenced validation insertion")

    monkeypatch.setattr(deterministic_checks, "validate", stale_validate)

    projection = campaign_automation.work_once(run_id)

    assert callbacks
    assert projection["status"] == "validating"
    with dbutil.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM fix_branch_validation "
            "WHERE fix_branch_id=?",
            (seed["branch_id"],),
        ).fetchone()["n"]
        statuses = conn.execute(
            "SELECT status FROM campaign_automation_event WHERE run_id=? ORDER BY id",
            (run_id,),
        ).fetchall()
    assert count == 1
    assert [row["status"] for row in statuses] == ["queued"]
def test_ready_run_auto_completes_only_after_durable_human_disposition(
    automation_home
):
    from bin import dispatch
    dispatch.init()

    run = _enqueue()
    entry = _entry(1)
    campaign_automation._record_selection(run, [entry])
    with dbutil.connect() as conn:
        claimed_id = int(
            conn.execute(
                "INSERT INTO work_dispatch"
                "(domain_id,dispatch_key,item_id,pool_id,standing_rank,points,played,"
                "rounds,work_type,destination,outcome,workorder_ref) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run["domain_id"], entry.key, entry.item_id, entry.standing.pool_id,
                    entry.rank, entry.points, entry.played, entry.standing.rounds,
                    entry.work_type, entry.destination, dispatch.OUTCOME_CLAIMED,
                    entry.item_id,
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO campaign_automation_dispatch(run_id,item_id,dispatch_id) "
            "VALUES (?,?,?)",
            (run["id"], entry.item_id, claimed_id),
        )
        conn.execute(
            "UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?",
            (run["id"],),
        )
        conn.commit()

    # Explicit work_once is inspection-only for paused states, and automatic
    # polling does not busy-loop while the human disposition is absent.
    assert campaign_automation.work_once(run["id"])["status"] == "ready_for_approval"
    assert campaign_automation.work_once() is None

    with dbutil.connect() as conn:
        conn.execute(
            "UPDATE work_dispatch SET outcome=?,detail=? WHERE id=?",
            (
                dispatch.OUTCOME_ROUTED_TO_HUMAN,
                "human disposition recorded",
                claimed_id,
            ),
        )
        conn.commit()

    completed = campaign_automation.work_once()
    assert completed["id"] == run["id"]
    assert completed["status"] == "complete"

def _blocked_retry_run(*, error="worker infrastructure failed"):
    run = _enqueue()
    campaign_automation._set_status(run["id"], "blocked", error=error)
    return campaign_automation.get_run(run["id"])


def test_retry_is_an_immutable_ui_intent_consumed_only_by_worker(
    automation_home, monkeypatch
):
    run = _blocked_retry_run()
    for name in (
        "CAMPAIGN_WORKER_REPO",
        "CAMPAIGN_VALIDATION_COMMANDS",
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
    ):
        monkeypatch.delenv(name, raising=False)

    requested = campaign_automation.retry(
        run["id"], actor="alice", source="ui:/campaigns/js-sdk-improvements"
    )
    duplicate = campaign_automation.retry(
        run["id"], actor="alice", source="ui:/campaigns/js-sdk-improvements"
    )

    assert requested["state"] == "queued"
    assert duplicate["id"] == requested["id"]
    assert campaign_automation.get_run(run["id"])["status"] == "blocked"
    with pytest.raises(ValueError, match="conflicting retry request"):
        campaign_automation.retry(
            run["id"], actor="alice", source="ui:/campaigns/different-source"
        )

    claimed = campaign_automation._claim_retry_request(run["id"])
    assert claimed["state"] == "claimed"
    applied = campaign_automation._consume_retry_request(run["id"])
    assert applied["state"] == "applied"
    assert campaign_automation.get_run(run["id"])["status"] == "queued"

    with dbutil.connect() as conn:
        events = conn.execute(
            "SELECT * FROM campaign_automation_retry_event WHERE request_id=? "
            "ORDER BY id", (requested["id"],)
        ).fetchall()
        run_events = conn.execute(
            "SELECT status,detail_json FROM campaign_automation_event WHERE run_id=? "
            "AND json_extract(detail_json,'$.retry_request_id')=?",
            (run["id"], requested["id"]),
        ).fetchall()
    assert [event["state"] for event in events] == ["claimed", "applied"]
    assert events[0]["to_revision_no"] is None
    assert (events[1]["from_revision_no"], events[1]["to_revision_no"]) == (0, 0)
    assert [(event["status"], json.loads(event["detail_json"])["event"])
            for event in run_events] == [("queued", "retry_applied")]


def test_retry_claim_and_apply_recover_at_both_crash_boundaries(
    automation_home
):
    run = _blocked_retry_run()
    request = campaign_automation.retry(run["id"], actor="alice")

    with pytest.raises(KeyboardInterrupt):
        campaign_automation._consume_retry_request(
            run["id"], after_claim=lambda _request: (_ for _ in ()).throw(
                KeyboardInterrupt()
            )
        )
    with dbutil.connect() as conn:
        assert [row["state"] for row in conn.execute(
            "SELECT state FROM campaign_automation_retry_event WHERE request_id=?",
            (request["id"],),
        )] == ["claimed"]
    assert campaign_automation.get_run(run["id"])["status"] == "blocked"

    with pytest.raises(KeyboardInterrupt):
        campaign_automation._consume_retry_request(
            run["id"], before_commit=lambda _state: (_ for _ in ()).throw(
                KeyboardInterrupt()
            )
        )
    with dbutil.connect() as conn:
        assert [row["state"] for row in conn.execute(
            "SELECT state FROM campaign_automation_retry_event WHERE request_id=?",
            (request["id"],),
        )] == ["claimed"]
    assert campaign_automation.get_run(run["id"])["status"] == "blocked"

    recovered = campaign_automation._consume_retry_request(run["id"])
    assert recovered["state"] == "applied"
    with dbutil.connect() as conn:
        assert [row["state"] for row in conn.execute(
            "SELECT state FROM campaign_automation_retry_event WHERE request_id=? "
            "ORDER BY id", (request["id"],)
        )] == ["claimed", "applied"]


def test_concurrent_retry_consumers_commit_one_transition(automation_home):
    run = _blocked_retry_run()
    request = campaign_automation.retry(run["id"], actor="alice")
    results = []
    errors = []

    def consume():
        try:
            results.append(campaign_automation._consume_retry_request(run["id"]))
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    workers = [threading.Thread(target=consume, daemon=True) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert not errors
    assert all(not worker.is_alive() for worker in workers)
    assert len(results) == 2
    assert any(result is not None and result["state"] == "applied" for result in results)
    assert all(result is None or result["state"] == "applied" for result in results)
    with dbutil.connect() as conn:
        states = [row["state"] for row in conn.execute(
            "SELECT state FROM campaign_automation_retry_event WHERE request_id=?",
            (request["id"],),
        )]
    assert states.count("claimed") == 1
    assert states.count("applied") == 1


def test_retry_refuses_stale_blocker_and_validation_contract(automation_home):
    stale_event_run = _blocked_retry_run()
    stale_event_request = campaign_automation.retry(
        stale_event_run["id"], actor="alice"
    )
    campaign_automation._set_status(
        stale_event_run["id"], "blocked", error="a newer blocking generation"
    )
    refused = campaign_automation._consume_retry_request(stale_event_run["id"])
    assert refused["state"] == "refused"
    assert refused["detail"]["reason"] == (
        "blocking event changed before retry consumption"
    )
    assert refused["id"] == stale_event_request["id"]

    campaign_automation._set_status(stale_event_run["id"], "cancelled")
    contract_run = _blocked_retry_run()
    contract_request = campaign_automation.retry(contract_run["id"], actor="alice")
    digest = "b" * 64
    payload = _canonical_validation_payload_for_test("b")
    with dbutil.connect() as conn:
        conn.execute(
            "INSERT INTO campaign_automation_validation_contract"
            "(run_id,repo_path,commands_json,environment_digest,environment_json) "
            "VALUES (?,?,?,?,?)",
            (contract_run["id"], "/worker/repo", '["true"]', digest, payload),
        )
        conn.commit()
    refused = campaign_automation._consume_retry_request(contract_run["id"])
    assert refused["state"] == "refused"
    assert refused["detail"]["reason"] == (
        "validation contract changed before retry consumption"
    )
    assert refused["id"] == contract_request["id"]


def _canonical_validation_payload_for_test(marker):
    commands = ["true"]
    digest, encoded, _normalized = deterministic_checks.environment_fingerprint(
        commands, _validation_environment(marker)
    )
    assert digest
    return encoded


def test_partial_runtime_revision_is_rolled_back_before_refusal(
    automation_home, monkeypatch
):
    _worker_env(monkeypatch, automation_home)
    run = _enqueue()
    original = campaign_automation._validation_settings(run)
    replacement = _validation_environment("b")
    monkeypatch.setenv(
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
        json.dumps(replacement, separators=(",", ":")),
    )
    campaign_automation._set_status(
        run["id"],
        "blocked",
        error="RuntimeError: validation runtime source mismatch: pinned vs live",
    )
    request = campaign_automation.retry(run["id"], actor="alice")
    real_event = campaign_automation._event

    def fail_after_revision_event(conn, run_row, **kwargs):
        event_id = real_event(conn, run_row, **kwargs)
        if kwargs["detail"].get("event") == "validation_contract_revised":
            raise RuntimeError("fault after revision event insert")
        return event_id

    monkeypatch.setattr(campaign_automation, "_event", fail_after_revision_event)
    refused = campaign_automation._consume_retry_request(run["id"])

    assert refused["state"] == "refused"
    assert refused["detail"]["reason_code"] == (
        "runtime-contract-revision-refused"
    )
    assert len(refused["detail"]["error_sha256"]) == 64
    with dbutil.connect() as conn:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "campaign_automation_validation_contract_revision WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"] == 0
        names = [json.loads(row["detail_json"]).get("event") for row in conn.execute(
            "SELECT detail_json FROM campaign_automation_event WHERE run_id=?",
            (run["id"],),
        )]
        terminal = conn.execute(
            "SELECT * FROM campaign_automation_retry_event WHERE request_id=? "
            "AND state='refused'", (request["id"],)
        ).fetchone()
    assert "validation_contract_revised" not in names
    assert terminal["from_environment_digest"] == original["environment_digest"]
    assert terminal["to_environment_digest"] == original["environment_digest"]



def _set_runtime_target(monkeypatch, marker):
    environment = _validation_environment(marker)
    monkeypatch.setenv("CAMPAIGN_WORKER_REPO", f"/nix/store/{marker * 32}-repo")
    monkeypatch.setenv(
        "CAMPAIGN_VALIDATION_ENVIRONMENT",
        json.dumps(environment, separators=(",", ":")),
    )
    return environment


def test_runtime_retry_binds_target_before_worker_consumption(
    automation_home, monkeypatch
):
    _worker_env(monkeypatch, automation_home)
    run = _enqueue()
    original = campaign_automation._validation_settings(run)
    target_b = _set_runtime_target(monkeypatch, "b")
    campaign_automation._set_status(
        run["id"],
        "blocked",
        error="RuntimeError: validation runtime source mismatch: A vs B",
    )

    request = campaign_automation.retry(run["id"], actor="alice")
    assert request["target_kind"] == "runtime-contract-revision"
    assert request["target_environment_digest"] != original["environment_digest"]
    assert len(request["target_config_sha256"]) == 64
    stored_target = json.loads(request["target_environment_json"])["environment"]
    assert stored_target["runtime_source"] == target_b["runtime_source"]
    assert stored_target["process_environment"]["CI"] == "1"

    _set_runtime_target(monkeypatch, "c")
    refused = campaign_automation._consume_retry_request(run["id"])

    assert refused["state"] == "refused"
    assert refused["detail"]["reason"] == (
        "target validation runtime changed before retry consumption"
    )
    assert campaign_automation.get_run(run["id"])["status"] == "blocked"
    with dbutil.connect() as conn:
        revisions = conn.execute(
            "SELECT COUNT(*) AS n FROM "
            "campaign_automation_validation_contract_revision WHERE run_id=?",
            (run["id"],),
        ).fetchone()["n"]
        terminal = conn.execute(
            "SELECT state FROM campaign_automation_retry_event "
            "WHERE request_id=? AND state IN ('applied','refused')",
            (request["id"],),
        ).fetchall()
    assert revisions == 0
    assert [row["state"] for row in terminal] == ["refused"]
    assert campaign_automation._consume_retry_request(run["id"]) is None


def test_runtime_retry_refuses_prior_digest_without_worker_livelock(
    automation_home, monkeypatch
):
    _worker_env(monkeypatch, automation_home)
    run = _enqueue()
    base = campaign_automation._validation_settings(run)

    applied_digests = []
    for marker in ("b", "c"):
        _set_runtime_target(monkeypatch, marker)
        campaign_automation._set_status(
            run["id"],
            "blocked",
            error=f"RuntimeError: validation runtime source mismatch: prior vs {marker}",
        )
        requested = campaign_automation.retry(run["id"], actor="alice")
        applied = campaign_automation._consume_retry_request(run["id"])
        assert applied["state"] == "applied"
        applied_digests.append(requested["target_environment_digest"])

    _set_runtime_target(monkeypatch, "b")
    campaign_automation._set_status(
        run["id"],
        "blocked",
        error="RuntimeError: validation runtime source mismatch: C vs prior B",
    )
    rollback = campaign_automation.retry(run["id"], actor="alice")
    assert rollback["target_environment_digest"] == applied_digests[0]

    refused = campaign_automation._consume_retry_request(run["id"])

    assert refused["state"] == "refused"
    assert refused["detail"]["reason_code"] == "runtime-contract-revision-refused"
    assert len(refused["detail"]["error_sha256"]) == 64
    with dbutil.connect() as conn:
        revisions = conn.execute(
            "SELECT revision_no,environment_digest FROM "
            "campaign_automation_validation_contract_revision WHERE run_id=? "
            "ORDER BY revision_no",
            (run["id"],),
        ).fetchall()
        terminal = conn.execute(
            "SELECT state FROM campaign_automation_retry_event "
            "WHERE request_id=? AND state IN ('applied','refused')",
            (rollback["id"],),
        ).fetchall()
    assert [(row["revision_no"], row["environment_digest"]) for row in revisions] == [
        (2, applied_digests[0]),
        (3, applied_digests[1]),
    ]
    assert base["environment_digest"] not in applied_digests
    assert [row["state"] for row in terminal] == ["refused"]
    assert campaign_automation.work_once() is None
    assert campaign_automation.work_once() is None


def test_retry_event_trigger_refuses_status_detail_and_binding_forgeries(
    automation_home
):
    run = _blocked_retry_run()
    blocker_id = run["events"][-1]["id"]
    request_sql = (
        "INSERT INTO campaign_automation_retry_request"
        "(run_id,campaign_id,blocked_event_id,validation_revision_no,"
        "validation_environment_digest,requested_by,identity_source,source,trace_id) "
        "VALUES (?,?,?,?,?,?,?,?,?)"
    )
    _refuses(
        "current authorized blocker",
        request_sql,
        (
            run["id"], run["campaign_id"], blocker_id, 0, "", "mallory",
            "forged-session", "ui:/campaigns/js-sdk-improvements", run["trace_id"],
        ),
    )
    _refuses(
        "current authorized blocker",
        request_sql,
        (
            run["id"], run["campaign_id"], blocker_id, 1, "f" * 64, "alice",
            "test-session", "ui:/campaigns/js-sdk-improvements", run["trace_id"],
        ),
    )
    request = campaign_automation.retry(run["id"], actor="alice")
    campaign_automation._claim_retry_request(run["id"])
    source = f"worker:campaign-automation:{run['id']}:retry"
    event_detail = {
        "event": "retry_applied",
        "retry_request_id": request["id"],
        "requested_by": "alice",
        "request_identity_source": "test-session",
    }
    with dbutil.connect() as conn:
        event_id = campaign_automation._event(
            conn,
            run,
            status="queued",
            actor=campaign_automation.WORKER_ACTOR,
            identity_source=campaign_automation.WORKER_IDENTITY_SOURCE,
            source=source,
            detail=event_detail,
        )
        conn.commit()

    sql = (
        "INSERT INTO campaign_automation_retry_event"
        "(request_id,state,from_revision_no,from_environment_digest,"
        "to_revision_no,to_environment_digest,worker_actor,worker_source,"
        "detail_json,campaign_event_id) VALUES (?,'applied',?,?,?,?,?,?,?,?)"
    )
    base = (
        request["id"], 0, "", 0, "", campaign_automation.WORKER_ACTOR,
        source, campaign_loop._canonical(event_detail), event_id,
    )
    _refuses("exact request lineage", sql, base)
    forged_detail = (*base[:-2], campaign_loop._canonical({"forged": True}), event_id)
    _refuses("exact request lineage", sql, forged_detail)
    forged_binding = (base[0], base[1], base[2], 1, "f" * 64, *base[5:])
    refused_detail = {
        "event": "retry_refused",
        "retry_request_id": request["id"],
        "requested_by": "alice",
        "request_identity_source": "test-session",
        "reason": "blocking event changed before retry consumption",
    }
    with dbutil.connect() as conn:
        refused_event_id = campaign_automation._event(
            conn,
            run,
            status="blocked",
            actor=campaign_automation.WORKER_ACTOR,
            identity_source=campaign_automation.WORKER_IDENTITY_SOURCE,
            source=source,
            detail=refused_detail,
        )
        conn.commit()
    refused_sql = (
        "INSERT INTO campaign_automation_retry_event"
        "(request_id,state,from_revision_no,from_environment_digest,"
        "to_revision_no,to_environment_digest,worker_actor,worker_source,"
        "detail_json,campaign_event_id) VALUES (?,'refused',?,?,?,?,?,?,?,?)"
    )
    _refuses(
        "exact request lineage",
        refused_sql,
        (
            request["id"], 0, "", 0, "", campaign_automation.WORKER_ACTOR,
            source, campaign_loop._canonical({"forged": True}), refused_event_id,
        ),
    )
    _refuses("exact request lineage", sql, forged_binding)


def test_startup_bootstraps_dispatch_before_first_selection(tmp_data_home):
    campaign_automation.init()
    with dbutil.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM work_dispatch').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM work_dispatch_pair').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM work_dispatch_recovery').fetchone()[0] == 0
        version = conn.execute('PRAGMA schema_version').fetchone()[0]
    campaign_automation.init()
    with dbutil.connect() as conn:
        assert conn.execute('PRAGMA schema_version').fetchone()[0] == version


def test_startup_repairs_missing_dispatch_in_current_campaign_schema(tmp_data_home):
    campaign_automation.init()
    with dbutil.connect() as conn:
        conn.execute('DROP TABLE work_dispatch_pair')
        conn.execute('DROP TABLE work_dispatch_recovery')
        conn.execute('DROP TABLE work_dispatch')
    campaign_automation.init()
    with dbutil.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM work_dispatch').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM work_dispatch_pair').fetchone()[0] == 0


def test_scheduler_update_preserves_pinned_author_program(monkeypatch):
    from bin import branch_author
    runtime = Path("/nix/store/" + "a" * 32 + "-author-runtime")
    program = runtime / "bin" / "campaign_vm_agent.py"
    original_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == program or original_is_file(path))
    monkeypatch.setenv("CAMPAIGN_AUTHOR_RUNTIME", str(runtime))
    config = campaign_automation._backend_config(
        branch_author, {"environment": {"kind": "unity-native-v1"}}
    )
    assert config["argv"][-1] == str(program)
    assert not any(arg.startswith("CAMPAIGN_AUTHOR_RUNTIME=") for arg in config["argv"])
    monkeypatch.setenv("CAMPAIGN_AUTHOR_RUNTIME", "/tmp/mutable-author")
    with pytest.raises(ValueError, match="immutable Nix runtime"):
        campaign_automation._backend_config(branch_author)


def test_generation_covers_all_findings_without_expanding_execution_batch(automation_home, monkeypatch):
    run = _enqueue(10)
    with dbutil.connect() as conn:
        for number in range(33):
            conn.execute(
                "INSERT INTO finding(campaign_id,slug,title,source_kind,root_cause) VALUES (?,?,?,?,?)",
                (run["campaign_id"], f"issue-{number}", f"Issue {number}", "github", "Reported defect"),
            )
    commands = []
    monkeypatch.setattr(campaign_automation, "_run_process", lambda argv, **kw: commands.append(argv) or {})
    campaign_automation._generate(run)
    assert commands[0][commands[0].index("--limit") + 1] == "33"
    assert campaign_automation.get_run(run["id"])["max_improvements"] == 10


def test_iteration_budget_exit_zero_is_incomplete_without_replaying_same_vm(vm_bridge, monkeypatch, capsys):
    attempts = []
    warning = "\x1b[33m⚠ Iteration budget reached (60/60) — response may be incomplete\x1b[0m"
    def run(*args, **kwargs):
        attempts.append(1)
        return 0, "Agent output\n" + warning + "\nVM shutdown\n", False
    _patch_run(monkeypatch, run)
    assert campaign_vm_agent.main() == 70
    assert len(attempts) == 1
    assert "agent did not finish: Iteration budget reached" in capsys.readouterr().err


def test_vm_lane_gets_only_scoped_rig_capability(vm_bridge, monkeypatch):
    from bin import lane_execution, rig_capabilities
    monkeypatch.setenv('CAMPAIGN_VM_TIMEOUT_SECONDS', '7800')
    monkeypatch.setenv('CAMPAIGN_HERMES_RUN_BUDGET_SECONDS', '7200')
    monkeypatch.setenv('WORKORDER_LANE_ID', '23')
    monkeypatch.setenv('WORKORDER_LANE_WORK_ID', '34')
    def payload(lane, work, *, repair=None):
        assert repair is None
        return {'title': 'Client reproduction'}
    monkeypatch.setattr(lane_execution, 'payload', payload)
    issued = []
    def issue(lane, work, *, ttl_seconds):
        issued.append((lane, work, ttl_seconds))
        return 'scoped-test-capability'
    monkeypatch.setattr(rig_capabilities, 'issue', issue)
    revoked = []
    monkeypatch.setattr(rig_capabilities, 'revoke', revoked.append)
    seen = {}
    def run(argv, **kwargs):
        seen['argv'] = argv
        return 0, 'done', False
    _patch_run(monkeypatch, run)
    assert campaign_vm_agent.main() == 0
    assert issued == [(23, 34, 7800)]
    assert revoked == ['scoped-test-capability']
    argv = seen['argv']
    assert '--disable-networking' in argv
    assert 'RIG_CLIENT_TOKEN=scoped-test-capability' in argv
    assert 'RIG_CLIENT_URL=http://10.0.2.100:18447/v1/client' in argv
    assert [argv[i+1] for i, arg in enumerate(argv) if arg == '--forward-host-loopback'] == ['18444', '18446', '18447']
    assert 'scoped-test-capability' not in argv[argv.index('--query')+1]


def test_review_pending_batch_does_not_block_next_ranked_batch(automation_home, monkeypatch):
    from bin import dispatch
    first = campaign_automation.enqueue('js-sdk-improvements', max_improvements=10, actor='alice')
    entries = [_entry(i) for i in range(1, 24)]
    monkeypatch.setattr(dispatch, 'queue', lambda domain: entries)
    original = campaign_automation._selected_entries(first, dispatch)
    assert [e.item_id for e in original] == [e.item_id for e in entries[:10]]
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?", (first['id'],))
    second = campaign_automation.enqueue('js-sdk-improvements', max_improvements=10, actor='alice')
    with pytest.raises(ValueError, match='active automation run'):
        campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    campaign_automation._set_status(second['id'], 'dispatching')
    chosen = campaign_automation._begin_validation_with_selection(second, dispatch)
    assert [e.item_id for e in chosen] == [e.item_id for e in entries[10:20]]
    assert campaign_automation.get_run(first['id'])['status'] == 'ready_for_approval'
    assert [e.item_id for e in campaign_automation._selected_entries(first, dispatch)] == [e.item_id for e in original]
    # A restart must retain the exact second batch despite a changed live ranking.
    monkeypatch.setattr(dispatch, 'queue', lambda domain: list(reversed(entries)))
    assert [e.item_id for e in campaign_automation._selected_entries(second, dispatch)] == [e.item_id for e in chosen]


def test_version_six_upgrade_releases_only_review_pending_campaign_slot(automation_home):
    campaign_automation.init()
    with dbutil.connect() as conn:
        conn.execute('DROP INDEX idx_campaign_automation_one_active')
        conn.execute("CREATE UNIQUE INDEX idx_campaign_automation_one_active ON campaign_automation_run(campaign_id) WHERE status NOT IN ('complete','cancelled')")
        conn.execute("UPDATE campaign_automation_schema_version SET version=6 WHERE component='campaign_automation'")
    campaign_automation.init()
    first = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?", (first['id'],))
    second = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    assert second['id'] != first['id']
    with pytest.raises(ValueError, match='active automation run'):
        campaign_automation.enqueue('js-sdk-improvements', actor='alice')


def test_settled_priorities_execute_while_other_judgements_remain_human(automation_home, monkeypatch):
    from bin import dispatch, standings_view
    run = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    monkeypatch.setattr(campaign_automation, '_domain_counts', lambda domain: {'matches': 10, 'human': 2, 'llm': 0, 'errors': 0})
    monkeypatch.setattr(standings_view, 'materialise', lambda: None)
    monkeypatch.setattr(dispatch, 'queue', lambda domain: [_entry(1)])
    seen = []
    def execute(run, selected):
        assert campaign_automation.get_run(run['id'])['status'] == 'validating'
        seen.extend(e.item_id for e in selected)
        return {'failed': 0, 'ready': True}
    monkeypatch.setattr(campaign_automation, '_dispatch_and_validate', execute)
    result = campaign_automation._work_once_owned(run['id'])
    assert result['status'] == 'ready_for_approval'
    assert seen == ['item-1']


def test_review_pending_project_flow_does_not_starve_next_batch(automation_home, monkeypatch):
    from bin import lane_execution
    first = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_automation_run SET status='ready_for_approval' WHERE id=?", (first['id'],))
    later = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    monkeypatch.setattr(lane_execution, 'pending', lambda run_id: None)
    checked = []
    monkeypatch.setattr(campaign_automation, '_maybe_complete', lambda run: checked.append(run['id']) or False)
    seen = []
    monkeypatch.setattr(campaign_automation, '_work_once_owned', lambda run_id: seen.append(run_id) or campaign_automation.get_run(run_id))
    result = campaign_automation.work_once()
    assert result['id'] == later['id']
    assert seen == [later['id']]
    assert checked == [first['id']]


@pytest.mark.parametrize('eligible', [False, True])
def test_waiting_human_worker_wakes_for_settled_priorities_without_judging_pending_pairs(automation_home, monkeypatch, eligible):
    from bin import dispatch, standings_view
    run = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    campaign_automation._set_status(run['id'], 'waiting_human')
    with dbutil.connect() as conn:
        config = conn.execute("SELECT id FROM job_configuration WHERE rater_type='human' LIMIT 1").fetchone()[0]
        conn.execute("INSERT INTO pending_judgement(config_id,tournament_db_path,match_id,trace_payload,domain_id) VALUES (?,'test',0,'{}',?)", (config, run['domain_id']))
    monkeypatch.setattr(dispatch, 'queue', lambda domain: [_entry(1)] if eligible else [])
    monkeypatch.setattr(standings_view, 'materialise', lambda: None)
    monkeypatch.setattr(campaign_automation, '_domain_counts', lambda domain: {'matches': 10, 'human': 1, 'llm': 0, 'errors': 0})
    executed = []
    def execute(run, selected):
        executed.extend(e.item_id for e in selected)
        return {'failed': 0, 'ready': True}
    monkeypatch.setattr(campaign_automation, '_dispatch_and_validate', execute)
    result = campaign_automation.work_once()
    if eligible:
        assert result['status'] == 'ready_for_approval'
        assert executed == ['item-1']
    else:
        assert result is None
        assert executed == []
        assert campaign_automation.get_run(run['id'])['status'] == 'waiting_human'
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM pending_judgement WHERE domain_id=? AND status='pending'", (run['domain_id'],)).fetchone()[0] == 1


@pytest.mark.parametrize('corrected_item', ['item-1', 'unrelated-item'])
def test_scope_correction_supersedes_only_its_original_branch_repair(automation_home, monkeypatch, corrected_item):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    run = seed['run']
    source = _validation_result(seed, seed['validation_id'], seed['source_sha'], False, seed['source_log_digest'], reused=True)
    assert campaign_automation._queue_repair(run, seed['branch_id'], source)
    monkeypatch.setattr(campaign_automation, '_corrected_execution_states', lambda _: {corrected_item: 'queued'})
    assert campaign_automation._repairs_pending(run) is (corrected_item != 'item-1')
    result = campaign_automation._claim_repair(run)
    assert (result['claim'] is None) is (corrected_item == 'item-1')
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM campaign_automation_repair_event WHERE run_id=? AND state='queued'", (run['id'],)).fetchone()[0] == 1


def test_unity_retry_binds_new_adapter_and_preserves_source(monkeypatch, tmp_path):
    from bin import unity_validation
    environment = {'kind': 'unity-native-v1', 'source_repo': '/nix/store/source',
                   'source_revision': 'a' * 40, 'editor_version': '6000.5.9f1',
                   'adapter_digest': unity_validation.adapter_digest(), 'check_timeout_s': 900}
    route = {'repo_path': '/worker/unity', 'source_urls': ['https://forge.example.com/decentraland/unity-explorer'],
             'environment': environment}
    path = tmp_path / 'route.json'
    path.write_text(json.dumps(route))
    monkeypatch.setenv('CAMPAIGN_UNITY_ROUTE', str(path))
    prior = {'repo_path': route['repo_path'], 'environment': {**environment, 'adapter_digest': 'b' * 64}}
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda run: prior)
    run = {'id': 4, 'last_error': 'ValueError: Unity adapter contract changed'}
    target = campaign_automation._retry_target_values(run)
    assert target['target_kind'] == 'runtime-contract-revision'
    decoded = campaign_automation._decode_retry_target(target)
    assert decoded['environment']['adapter_digest'] == environment['adapter_digest']
    route['environment']['source_revision'] = 'c' * 40
    path.write_text(json.dumps(route))
    with pytest.raises(ValueError, match='preserve repository and source revision'):
        campaign_automation._retry_target_values(run)


def test_unity_adapter_mismatch_blocks_before_claiming_agent(monkeypatch):
    from bin import unity_validation
    monkeypatch.setattr(unity_validation, 'adapter_digest', lambda: 'a' * 64)
    monkeypatch.setattr(campaign_automation, '_claim_repair',
                        lambda run: pytest.fail('Incompatible contract must not claim an agent'))
    with pytest.raises(ValueError, match='Unity adapter contract changed'):
        campaign_automation._progress_validation({'id': 4}, {
            'environment': {'kind': 'unity-native-v1', 'adapter_digest': 'b' * 64}})


def test_unity_adapter_upgrade_retry_passes_database_and_revises_contract(automation_home, monkeypatch, tmp_path):
    from bin import unity_validation
    _worker_env(monkeypatch, automation_home)
    run = campaign_automation.enqueue('js-sdk-improvements', max_improvements=1, actor='alice')
    environment = {'kind': 'unity-native-v1', 'source_repo': '/nix/store/source',
                   'source_revision': 'a' * 40, 'editor_version': '6000.5.9f1',
                   'adapter_digest': 'b' * 64, 'check_timeout_s': 900}
    digest, encoded, normalized = unity_validation.fingerprint(unity_validation.COMMANDS, environment)
    original = {'repo_path': '/worker/unity', 'commands': unity_validation.COMMANDS,
                'environment': normalized, 'environment_digest': digest, 'environment_json': encoded}
    monkeypatch.setattr(campaign_automation, '_validation_settings_from_environment', lambda: original)
    campaign_automation._validation_settings(run)
    path = tmp_path / 'route.json'
    path.write_text(json.dumps({'repo_path': '/worker/unity',
        'source_urls': ['https://forge.example.com/decentraland/unity-explorer'],
        'environment': {**environment, 'adapter_digest': unity_validation.adapter_digest()}}))
    monkeypatch.setenv('CAMPAIGN_UNITY_ROUTE', str(path))
    campaign_automation._set_status(run['id'], 'blocked', error='ValueError: Unity adapter contract changed')
    request = campaign_automation.retry(run['id'], actor='alice')
    assert request['target_kind'] == 'runtime-contract-revision'
    applied = campaign_automation._consume_retry_request(run['id'])
    assert applied['state'] == 'applied'
    revised = campaign_automation._validation_settings(run)
    assert revised['environment']['adapter_digest'] == unity_validation.adapter_digest()
    assert revised['environment_digest'] != digest
    assert revised['environment']['source_revision'] == environment['source_revision']


def test_multiple_batches_can_record_blockers_but_retries_remain_serial(automation_home):
    first = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    campaign_automation._set_status(first['id'], 'ready_for_approval')
    second = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    campaign_automation._set_status(second['id'], 'blocked', error='Second batch blocker')
    campaign_automation._set_status(first['id'], 'blocked', error='Review repair contract mismatch')
    assert campaign_automation.get_run(first['id'])['last_error'] == 'Review repair contract mismatch'
    assert campaign_automation.get_run(second['id'])['last_error'] == 'Second batch blocker'
    campaign_automation.retry(first['id'], actor='alice')
    two = campaign_automation.retry(second['id'], actor='alice')
    assert campaign_automation._consume_retry_request(first['id'])['state'] == 'applied'
    assert campaign_automation._consume_retry_request(second['id']) is None
    with dbutil.connect(readonly=True) as conn:
        assert campaign_automation._retry_request_projection(conn, two['id'])['state'] == 'queued'
    campaign_automation._set_status(first['id'], 'ready_for_approval')
    assert campaign_automation._consume_retry_request(second['id'])['state'] == 'applied'


def test_retry_slot_is_rechecked_after_claim(automation_home):
    first = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    campaign_automation._set_status(first['id'], 'ready_for_approval')
    second = _blocked_retry_run()
    campaign_automation.retry(second['id'], actor='alice')
    def occupy(_):
        campaign_automation._set_status(first['id'], 'queued')
    assert campaign_automation._consume_retry_request(second['id'], after_claim=occupy)['state'] == 'claimed'
    assert campaign_automation.get_run(second['id'])['status'] == 'blocked'
    campaign_automation._set_status(first['id'], 'ready_for_approval')
    assert campaign_automation._consume_retry_request(second['id'])['state'] == 'applied'


def test_version_nine_upgrade_preserves_blocked_batches_and_active_uniqueness(automation_home):
    campaign_automation.init()
    with dbutil.connect() as conn:
        conn.execute('DROP INDEX idx_campaign_automation_one_active')
        conn.execute("CREATE UNIQUE INDEX idx_campaign_automation_one_active ON campaign_automation_run(campaign_id) WHERE status NOT IN ('complete','cancelled','ready_for_approval')")
        conn.execute("UPDATE campaign_automation_schema_version SET version=9 WHERE component='campaign_automation'")
    campaign_automation.init()
    first = campaign_automation.enqueue('js-sdk-improvements', actor='alice')
    campaign_automation._set_status(first['id'], 'ready_for_approval')
    second = _blocked_retry_run()
    campaign_automation._set_status(first['id'], 'blocked', error='Independent failure')
    campaign_automation._set_status(first['id'], 'queued')
    with pytest.raises(sqlite3.IntegrityError):
        campaign_automation._set_status(second['id'], 'queued')
    assert campaign_automation.get_run(second['id'])['status'] == 'blocked'


def test_dropped_report_only_affects_batch_that_selected_it(automation_home):
    from bin import lane_execution
    run = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    campaign_automation._record_selection(run, [_entry(1)])
    lane_execution.init()
    with dbutil.connect() as conn:
        for item in ('item-1', 'another-batch-item'):
            campaign_loop._insert_activity(conn, run['campaign_id'], None, 'alice',
                'work_order_dropped', {'origin_item_id': item},
                json.dumps({'source': 'test', 'identity_source': 'test-session'}))
    assert campaign_automation._corrected_execution_states(run['id']) == {'item-1': 'excluded'}


@pytest.mark.parametrize('states,ready', [
    ({'item-1': 'authored', 'another-batch-item': 'excluded'}, True),
    ({'another-batch-item': 'excluded'}, False),
])
def test_readiness_matches_selected_identities_not_terminal_count(automation_home, monkeypatch, states, ready):
    from bin import dispatch
    run = campaign_automation.enqueue('js-sdk-improvements', actor='alice', source='project-flow')
    campaign_automation._record_selection(run, [_entry(1)])
    monkeypatch.setattr(campaign_automation, '_selected_dispatch_rows', lambda *_: [])
    monkeypatch.setattr(campaign_automation, '_corrected_execution_states', lambda _: states)
    monkeypatch.setattr(campaign_automation, '_repairs_pending', lambda _: False)
    projection = campaign_automation._outcome_projection(run, dispatch, environment_digest='a' * 64)
    assert projection['ready'] is ready


def test_next_repair_claim_waits_for_its_draft_compiler_jobs(automation_home, monkeypatch):
    from bin import unity_validation
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _validation_result(seed, seed['validation_id'], seed['source_sha'], False,
                                seed['source_log_digest'], reused=True)
    assert campaign_automation._queue_repair(seed['run'], seed['branch_id'], source)
    claim = campaign_automation._claim_repair(seed['run'])['claim']
    jobs = unity_validation.enqueue(dict(id=seed['branch_id'], head_sha='d' * 40,
                                         base_sha='d' * 40), 'e' * 64)
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE incomplete_draft_native_job(job_id INTEGER PRIMARY KEY,manifest_sha256 TEXT)')
        conn.executemany('INSERT INTO incomplete_draft_native_job VALUES (?,?)',
                         [(job['id'], 'f' * 64) for job in jobs])
    monkeypatch.setenv('CAMPAIGN_REPAIR_INFRA_BACKOFF_SECONDS', '0')
    error = RuntimeError('author failed')
    error.draft_feedback = {'state': 'queued', 'manifest_sha256': 'f' * 64,
                            'job_ids': [job['id'] for job in jobs]}
    assert campaign_automation._expire_repair_lease(seed['run'], claim, error) == 'retry'
    waiting = campaign_automation._claim_repair(seed['run'])
    assert waiting['claim'] is None and waiting['awaiting_draft_checks']
    assert waiting['worker_active'] is False
    with dbutil.connect() as conn:
        conn.execute("UPDATE unity_validation_job SET state='failed'")
    resumed = campaign_automation._claim_repair(seed['run'])
    assert resumed['claim'] is not None
    assert resumed['claim']['attempt_no'] == claim['attempt_no']


@pytest.mark.parametrize('case,expected', [
    ('complete', True), ('running', False), ('missing', False),
    ('wrong-environment', False), ('stale-head', False), ('blocked', False),
    ('already-recorded', False), ('unselected', False),
])
def test_completed_native_checks_collected_without_waiting(automation_home, monkeypatch, case, expected):
    from bin import deterministic_checks, unity_validation
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    unity_validation.init()
    digest = seed['environment_digest'] if case == 'already-recorded' else 'e' * 64
    settings = {'environment_digest': digest, 'commands': ['native-check'], 'environment': {}}
    with dbutil.connect() as conn:
        for platform in ('windows', 'macos'):
            if platform == 'macos' and case == 'missing':
                continue
            state = case if platform == 'macos' and case in ('running', 'blocked') else 'failed'
            conn.execute('INSERT INTO unity_validation_job(fix_branch_id,head_sha,base_sha,platform,environment_digest,state) VALUES (?,?,?,?,?,?)',
                         (seed['branch_id'], 'f' * 40 if case == 'stale-head' else seed['source_sha'],
                          seed['source_sha'], platform, 'd' * 64 if case == 'wrong-environment' else digest, state))
    if case == 'unselected':
        monkeypatch.setattr(campaign_automation, '_selected_dispatch_rows', lambda *_: [])
    calls = []
    result = {'passed': False, 'tested_sha': seed['source_sha']}
    def validate(branch_id, **kwargs):
        calls.append(branch_id)
        assert callable(kwargs['before_record_locked'])
        return result
    monkeypatch.setattr(deterministic_checks, 'validate', validate)
    monkeypatch.setattr(campaign_automation, '_finish_authored_repair', lambda *_: None)
    queued = []
    monkeypatch.setattr(campaign_automation, '_queue_repair', lambda run, branch_id, result: queued.append(branch_id))
    campaign_automation._collect_completed_native_checks(seed['run'], settings)
    assert calls == ([seed['branch_id']] if expected else [])
    assert queued == calls


def test_native_results_are_collected_before_repair_claim(monkeypatch):
    from bin import unity_validation
    order = []
    monkeypatch.setattr(unity_validation, 'adapter_digest', lambda: 'a' * 64)
    monkeypatch.setattr(campaign_automation, '_collect_completed_native_checks', lambda *_: order.append('collect'))
    def claim(_):
        order.append('claim')
        raise RuntimeError('test stops before executing an agent')
    monkeypatch.setattr(campaign_automation, '_claim_repair', claim)
    with pytest.raises(RuntimeError, match='test stops'):
        campaign_automation._progress_validation({'id': 1}, {
            'environment': {'kind': 'unity-native-v1', 'adapter_digest': 'a' * 64}})
    assert order == ['collect', 'claim']


@pytest.mark.parametrize('first_state', ['backoff', 'exhausted', 'draft-checks'])
def test_deferred_repair_does_not_hide_later_candidate(monkeypatch, first_state):
    seen = []
    def candidate(run, skipped):
        seen.append(set(skipped))
        if not skipped:
            return {'claim': None, 'worker_active': False,
                    'backoff_active': first_state != 'exhausted',
                    'infra_exhausted': first_state == 'exhausted',
                    '_deferred_branch_id': 13}
        assert skipped == {13}
        return {'claim': {'fix_branch_id': 14}, 'worker_active': False,
                'backoff_active': False, 'infra_exhausted': False}
    monkeypatch.setattr(campaign_automation, '_claim_repair_candidate', candidate)
    result = campaign_automation._claim_repair({'id': 1})
    assert result['claim']['fix_branch_id'] == 14
    assert seen == [set(), {13}]
    assert '_deferred_branch_id' not in result


def test_live_repair_stops_queue_scan(monkeypatch):
    calls = []
    def candidate(run, skipped):
        calls.append(set(skipped))
        return {'claim': None, 'worker_active': True, 'backoff_active': False,
                'infra_exhausted': False, '_deferred_branch_id': None}
    monkeypatch.setattr(campaign_automation, '_claim_repair_candidate', candidate)
    assert campaign_automation._claim_repair({'id': 1})['worker_active']
    assert calls == [set()]


def test_repair_queue_with_exhaustion_and_backoff_remains_retryable(monkeypatch):
    def candidate(run, skipped):
        if not skipped:
            return {'claim': None, 'worker_active': False, 'backoff_active': False,
                    'infra_exhausted': True, '_deferred_branch_id': 13}
        if skipped == {13}:
            return {'claim': None, 'worker_active': False, 'backoff_active': True,
                    'infra_exhausted': False, '_deferred_branch_id': 14}
        assert skipped == {13, 14}
        return {'claim': None, 'worker_active': False, 'backoff_active': False,
                'infra_exhausted': False}
    monkeypatch.setattr(campaign_automation, '_claim_repair_candidate', candidate)
    result = campaign_automation._claim_repair({'id': 1})
    assert result['backoff_active']
    assert not result['infra_exhausted']


def test_database_backoff_leaves_other_selected_repair_runnable(automation_home, monkeypatch):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch, max_improvements=2)
    monkeypatch.setattr(campaign_automation, '_record_repair_refuted', lambda *_: None)
    delayed_branch = _append_refuted_repair_branch(seed, automation_home)
    with dbutil.connect() as conn:
        started = dict(conn.execute("SELECT * FROM campaign_automation_repair_event WHERE fix_branch_id=? AND state='started' ORDER BY id DESC LIMIT 1", (delayed_branch,)).fetchone())
        campaign_automation._repair_event(conn, seed['run'], started, state='heartbeat',
            detail={'classification': 'command-error', 'retrying': True},
            worker_lease_id=started['worker_lease_id'], lease_expires_at=campaign_automation._utc_timestamp(300))
    source = _validation_result(seed, seed['validation_id'], seed['source_sha'], False,
                                seed['source_log_digest'], reused=True)
    assert campaign_automation._queue_repair(seed['run'], seed['branch_id'], source)
    result = campaign_automation._claim_repair(seed['run'])
    assert result['claim']['fix_branch_id'] == seed['branch_id']
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM campaign_automation_repair_event WHERE fix_branch_id=? AND state='started'", (delayed_branch,)).fetchone()[0] == 1


@pytest.mark.parametrize('binding_state', ['authorized', 'missing', 'superseded', 'disposed'])
def test_completed_corrected_lane_checks_are_collected_without_original_dispatch(
    automation_home, monkeypatch, binding_state,
):
    from bin import deterministic_checks, lane_execution, unity_validation
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    unity_validation.init()
    digest = 'e' * 64
    with dbutil.connect() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS campaign_lane_execution(id INTEGER PRIMARY KEY)')
        for platform in ('windows', 'macos'):
            conn.execute('INSERT INTO unity_validation_job(fix_branch_id,head_sha,base_sha,platform,environment_digest,state) VALUES (?,?,?,?,?,?)',
                         (seed['branch_id'], seed['source_sha'], seed['source_sha'], platform, digest, 'passed'))
    monkeypatch.setattr(campaign_automation, '_selected_dispatch_rows', lambda *_: [])
    monkeypatch.setattr(campaign_automation, '_repair_disposition_branches',
                        lambda _: {seed['branch_id']} if binding_state == 'disposed' else set())
    def binding(branch_id, *, run_id):
        assert branch_id == seed['branch_id'] and run_id == seed['run']['id']
        if binding_state == 'superseded':
            raise ValueError('Repair candidate no longer belongs to an active exact lane contract')
        return {'id': 1} if binding_state == 'authorized' else None
    monkeypatch.setattr(lane_execution, 'repair_binding', binding)
    calls = []
    def validate(branch_id, **kwargs):
        assert kwargs['standing'] is None
        assert callable(kwargs['before_record_locked'])
        calls.append(branch_id)
        return {'passed': True, 'tested_sha': seed['source_sha']}
    monkeypatch.setattr(deterministic_checks, 'validate', validate)
    monkeypatch.setattr(campaign_automation, '_finish_authored_repair', lambda *_: 'passed')
    campaign_automation._collect_completed_native_checks(seed['run'], {
        'environment_digest': digest, 'commands': ['native-check'], 'environment': {}})
    assert calls == ([seed['branch_id']] if binding_state == 'authorized' else [])


def test_native_results_finishing_during_exhausted_repair_are_collected(monkeypatch):
    from bin import unity_validation
    order = []
    monkeypatch.setattr(unity_validation, 'adapter_digest', lambda: 'a' * 64)
    monkeypatch.setattr(campaign_automation, '_collect_completed_native_checks', lambda *_: order.append('collect'))
    monkeypatch.setattr(campaign_automation, '_claim_repair', lambda _: {
        'infra_exhausted': False, 'worker_active': False, 'backoff_active': False, 'claim': {'id': 1}})
    def repair(*_):
        order.append('repair failed after other checks finished')
        raise RuntimeError('author exhausted')
    monkeypatch.setattr(campaign_automation, '_run_repair', repair)
    monkeypatch.setattr(campaign_automation, '_expire_repair_lease', lambda *_: 'exhausted')
    monkeypatch.setattr(campaign_automation, '_outcome_projection', lambda *_, **kw: kw)
    result = campaign_automation._progress_validation({'id': 1}, {
        'environment_digest': 'b' * 64,
        'environment': {'kind': 'unity-native-v1', 'adapter_digest': 'a' * 64}})
    assert result['backoff_active'] is True
    assert result['repair_action']['state'] == 'execution-exhausted'
    assert order == ['collect', 'repair failed after other checks finished', 'collect']
    monkeypatch.setattr(campaign_automation, '_claim_repair', lambda _: {'infra_exhausted': True})
    with pytest.raises(RuntimeError, match='automatic repair execution retries exhausted'):
        campaign_automation._progress_validation({'id': 1}, {'environment': {}})


def test_retry_collects_completed_native_checks_before_authoring(monkeypatch):
    order = []
    settings = {'environment': {'kind': 'unity-native-v1'}}
    monkeypatch.setattr(campaign_automation, '_validation_settings', lambda _: settings)
    monkeypatch.setattr(campaign_automation, '_selected_entries', lambda *_: ['entry'])
    monkeypatch.setattr(campaign_automation, '_dispatch_entries_due', lambda *_: (['entry'], False))
    monkeypatch.setattr(campaign_automation, '_collect_completed_native_checks', lambda *_: order.append('collect'))
    def author(*_):
        order.append('author')
        raise RuntimeError('stop before an agent executes')
    monkeypatch.setattr(campaign_automation, '_dispatch_exact', author)
    with pytest.raises(RuntimeError, match='stop before an agent executes'):
        campaign_automation._resume_validation({'id': 1})
    assert order == ['collect', 'author']


def test_exhausted_worker_does_not_prevent_next_repair_tick(monkeypatch):
    claims = iter([{'id': 1}, {'id': 2}])
    monkeypatch.setattr(campaign_automation, '_claim_repair', lambda _: {
        'infra_exhausted': False, 'worker_active': False, 'backoff_active': False,
        'claim': next(claims)})
    attempted = []
    def repair(run, claim, settings):
        attempted.append(claim['id'])
        if claim['id'] == 1:
            raise RuntimeError('first branch exhausted')
        return {'state': 'authored', 'branch_id': 2}
    monkeypatch.setattr(campaign_automation, '_run_repair', repair)
    monkeypatch.setattr(campaign_automation, '_expire_repair_lease', lambda *_: 'exhausted')
    monkeypatch.setattr(campaign_automation, '_outcome_projection', lambda *_, **kw: kw)
    settings = {'environment': {}, 'environment_digest': 'a' * 64}
    first = campaign_automation._progress_validation({'id': 1}, settings)
    second = campaign_automation._progress_validation({'id': 1}, settings)
    assert first['repair_action']['state'] == 'execution-exhausted'
    assert second['repair_action'] == {'state': 'authored', 'branch_id': 2}
    assert attempted == [1, 2]


def test_retry_keeps_execution_counts_when_fresh_repair_is_queued(automation_home, monkeypatch):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    source = _validation_result(seed, seed['validation_id'], seed['source_sha'], False,
                                seed['source_log_digest'], reused=True)
    assert campaign_automation._queue_repair(seed['run'], seed['branch_id'], source)
    with dbutil.connect(readonly=True) as conn:
        old_boundary = campaign_automation._repair_reset_boundary(conn, seed['run']['id'])
        assert campaign_automation._retry_repair_boundary(conn, seed['run']['id']) == old_boundary
    claim = campaign_automation._claim_repair(seed['run'])['claim']
    assert claim is not None
    with dbutil.connect(readonly=True) as conn:
        assert campaign_automation._retry_repair_boundary(conn, seed['run']['id']) == claim['started_event_id']


def test_repair_queued_after_blocking_preserves_retryable_event(automation_home, monkeypatch):
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    run_id = seed['run']['id']
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_automation_run SET status='blocked',last_error='execution exhausted' WHERE id=?", (run_id,))
    source = _validation_result(seed, seed['validation_id'], seed['source_sha'], False,
                                seed['source_log_digest'], reused=True)
    assert campaign_automation._queue_repair(seed['run'], seed['branch_id'], source)
    with dbutil.connect(readonly=True) as conn:
        event = conn.execute('SELECT status FROM campaign_automation_event WHERE run_id=? ORDER BY id DESC LIMIT 1', (run_id,)).fetchone()
        assert event['status'] == 'blocked'
    request = campaign_automation.retry(run_id, actor='alice')
    assert request['state'] == 'queued'
    applied = campaign_automation._consume_retry_request(run_id)
    assert applied['state'] == 'applied'
    assert applied['detail']['repair_reset_after_event_id'] == 0
    assert campaign_automation.get_run(run_id)['status'] == 'validating'


def test_compile_pass_routes_unresolved_behavior_failure_to_repair(automation_home, monkeypatch):
    from bin import fix_branches
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    compiled = fix_branches.record_validation(
        seed['branch_id'], seed['source_sha'], passed=True, green_cmd='compile',
        log_digest='e' * 64,
    )
    result = _validation_result(seed, compiled, seed['source_sha'], True, 'e' * 64, reused=False)
    effective = campaign_automation._aggregate_validation_result(seed['branch_id'], result)
    assert effective['passed'] is False
    assert effective['validation_id'] == seed['validation_id']
    assert effective['check_result'] == result
    from bin import dispatch
    projection = campaign_automation._outcome_projection(
        seed['run'], dispatch,
        validations=[{'fix_branch_id': seed['branch_id'], **result}],
        environment_digest=seed['environment_digest'],
    )
    assert projection['ready'] is False
    assert campaign_automation._queue_repair(seed['run'], seed['branch_id'], effective)
    event = campaign_automation.get_run(seed['run']['id'])['repair_events'][-1]
    assert event['source_validation_id'] == seed['validation_id']
    assert event['source_log_digest'] == seed['source_log_digest']


def test_repair_completion_keeps_behavior_failure_after_compile_pass(automation_home, monkeypatch):
    from bin import deterministic_checks
    seed = _seed_automatic_repair_run(automation_home, monkeypatch)
    _install_validation_backend(monkeypatch, seed, repaired_passes=False)
    _install_repair_backend(monkeypatch, seed)
    run_id = seed['run']['id']
    campaign_automation.work_once(run_id)
    campaign_automation.work_once(run_id)
    failed = deterministic_checks.validate(seed['branch_id'])
    with dbutil.connect() as conn:
        compiled = conn.execute(
            'INSERT INTO fix_branch_validation(fix_branch_id,tested_sha,green_cmd,passed,log_digest) '
            'VALUES (?,?,?,?,?)',
            (seed['branch_id'], failed['tested_sha'], 'compile', 1, 'e' * 64),
        ).lastrowid
    result = _validation_result(seed, compiled, failed['tested_sha'], True, 'e' * 64, reused=False)
    state = campaign_automation._finish_authored_repair(seed['run'], seed['branch_id'], result)
    assert state == 'failed'
    assert _repair_states(run_id) == ['queued', 'started', 'authored', 'failed', 'queued']
    events = campaign_automation.get_run(run_id)['repair_events']
    assert events[-2]['result_validation_id'] == failed['validation_id']
    assert events[-1]['source_validation_id'] == failed['validation_id']
