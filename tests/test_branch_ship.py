"""bin/branch_ship.py, the fail-closed ship gateway. The release client is a stub script recording argv (no temporalio); every refusal is asserted by reason code."""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from bin import deployment_receipts, workflow_runs
from bin.release_workflow.models import DeploymentEvidence, ReceiptVerification
from tests.test_fix_branches import (
    _approved_branch,
    _commit,
    _git,
    _make_repo,
    _registered,
    _validate_current,
)


@pytest.fixture
def fb(tmp_data_home):
    from bin import fix_branches as mod

    mod.init()
    return mod

@pytest.fixture
def ship(fb, monkeypatch):
    from bin import branch_ship as mod

    monkeypatch.setenv("DT_OPERATOR", "changeme")
    monkeypatch.setenv("DT_IDENTITY_SOURCE", "pytest:test-session")
    return mod

@pytest.fixture
def repo(tmp_path) -> Path:
    checkout = _make_repo(tmp_path)
    _git(checkout, "remote", "add", "origin", ORIGIN)
    return checkout

@pytest.fixture
def stub_client(tmp_path, monkeypatch):
    """Records argv as JSON and prints the 'started <workflow_id>' line the real client prints."""
    record = tmp_path / "client-argv.json"
    script = tmp_path / "stub_client.py"
    script.write_text(
        "import json, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "repo, commit = sys.argv[2], sys.argv[3]\n"
        "generation = sys.argv[sys.argv.index('--launch-generation') + 1]\n"
        "wid = f'release:{repo}:{commit}:ship:{generation}'\n"
        "result = {'version': 1, 'outcome': 'started', 'workflow_id': wid, "
        "'temporal_run_id': f'run-{generation}'}\n"
        "print('release-start-result ' + json.dumps(result, sort_keys=True, separators=(',', ':')))\n"
    )
    cmd = f"{sys.executable} {script}"
    from bin import branch_ship as mod

    monkeypatch.setattr(mod, "_release_client_command", lambda: cmd)
    return {"cmd": cmd, "record": record}

@pytest.fixture
def failing_client(tmp_path):
    """Exits nonzero (temporal down, etc.)."""
    script = tmp_path / "boom_client.py"
    script.write_text(
        "import sys\n"
        "print('cannot connect to temporal', file=sys.stderr)\n"
        "sys.exit(3)\n"
    )
    return f"{sys.executable} {script}"

ORIGIN = "https://github.com/acme/catalyrst-e2e.git"

def _ship(ship, bid, stub_client, **kw) -> dict:
    return ship.ship_branch(bid, requested_by="changeme", **kw)

def _refused(ship, bid, stub_client) -> str:
    """The ShipRefused reason code for shipping ``bid`` now."""
    with pytest.raises(ship.ShipRefused) as exc:
        _ship(ship, bid, stub_client)
    return exc.value.reason


def _is_stub_launch(args, stub_client) -> bool:
    prefix = stub_client["cmd"].split()
    prefix[0] = str(Path(prefix[0]).resolve())
    argv = args[0] if args else []
    return isinstance(argv, list) and argv[: len(prefix)] == prefix

def _shipped(fb, catalog, repo, ship, stub_client) -> tuple:
    bid = _approved_branch(fb, catalog, repo)
    return bid, _ship(ship, bid, stub_client)["workflow_id"]

def _finish_run(wfid: str, status: str) -> int:
    with workflow_runs.dbutil.connect(readonly=True) as conn:
        launch = conn.execute(
            "SELECT launch.temporal_run_id, ship.tested_sha, request.repo "
            "FROM fix_branch_ship_launch_event launch "
            "JOIN fix_branch_ship ship ON ship.id=launch.ship_id "
            "JOIN fix_branch_ship_request request ON request.ship_id=ship.id "
            "WHERE launch.workflow_id=? AND launch.state='launched' "
            "ORDER BY launch.id DESC LIMIT 1",
            (wfid,),
        ).fetchone()
    assert launch is not None
    detail = {
        "repo_key": launch["repo"],
        "commit_sha": launch["tested_sha"],
        "release_mode": "production",
    }
    rid = workflow_runs.start(
        temporal_workflow_id=wfid,
        temporal_run_id=launch["temporal_run_id"],
        detail=detail,
    )
    if status == "done":
        artifact_digest = hashlib.sha256(
            f"artifact:{launch['tested_sha']}".encode()
        ).hexdigest()
        evidence = DeploymentEvidence(
            repo_key=launch["repo"],
            commit_sha=launch["tested_sha"],
            artifact_digest=artifact_digest,
            deployment_ref=f"deploy://production/{launch['tested_sha']}",
            provider_receipt_digest=hashlib.sha256(
                f"provider:{wfid}:{launch['temporal_run_id']}".encode()
            ).hexdigest(),
            release_mode="production",
        )
        receipt = deployment_receipts.record_verified_receipt(
            evidence,
            ReceiptVerification(
                verified=True,
                verified_by="pytest-independent-verifier",
                verification_source="pytest:deployment-api",
            ),
            workflow_id=wfid,
            temporal_run_id=launch["temporal_run_id"],
        )
        detail.update(
            artifact_digest=artifact_digest,
            deployment_receipt=receipt.projection(),
        )
    workflow_runs.set_status(rid, status, detail=detail)
    return rid

def _rolled_back(fb, catalog, repo, ship, stub_client) -> int:
    bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
    _finish_run(wfid, "rolled-back")
    ship.sync_completion(bid)
    assert fb.get_branch(bid)["status"] == "rolled-back"
    return bid

class TestShipRefused:
    def test_failed_branch_refused(self, fb, repo, ship, stub_client):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False)
        assert _refused(ship, bid, stub_client) == "failed"
        assert not stub_client["record"].exists()

    def test_rejected_branch_refused(self, fb, repo, ship, stub_client):
        bid = _registered(fb, repo)
        fb.record_review(bid, reviewer="changeme", decision="reject",
                         rationale="wrong approach")
        assert _refused(ship, bid, stub_client) == "rejected"
        assert not stub_client["record"].exists()

    def test_merely_validated_refused(self, fb, repo, ship, stub_client):
        bid = _registered(fb, repo)
        _validate_current(fb, bid)
        assert _refused(ship, bid, stub_client) == "not-approved"

    def test_stale_branch_refused(self, fb, catalog, repo, ship, stub_client):
        bid = _approved_branch(fb, catalog, repo)
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "late.txt", "late\n", "late tweak")
        _git(repo, "checkout", "main")
        fb.refresh_head(bid)
        assert fb.get_branch(bid)["status"] == "stale"
        assert _refused(ship, bid, stub_client) == "stale"
        assert not stub_client["record"].exists()

    def test_tip_moved_after_approval_refused_via_refresh(self, fb, catalog,
                                                          repo, ship,
                                                          stub_client):
        """The DB still says 'approved' but the tip moved AFTER approval: the gateway's own refresh_head must detect it."""
        bid = _approved_branch(fb, catalog, repo)
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "sneak.txt", "sneak\n", "sneak in after approval")
        _git(repo, "checkout", "main")
        assert fb.get_branch(bid)["status"] == "approved"
        assert _refused(ship, bid, stub_client) == "stale"
        assert not stub_client["record"].exists()
        assert fb.get_branch(bid)["status"] == "stale"

    def test_client_failure_surfaces_no_false_success(self, fb, catalog, repo,
                                                      ship, failing_client,
                                                      monkeypatch):
        monkeypatch.setattr(ship, "_release_client_command", lambda: failing_client)
        bid = _approved_branch(fb, catalog, repo)
        with pytest.raises(ship.ShipClientError, match="exited 3"):
            ship.ship_branch(bid, requested_by="changeme")
        assert fb.get_branch(bid)["status"] == "shipping"
        ship_row = fb.latest_ship(bid)
        assert [row["state"] for row in ship.ship_state.launch_history(ship_row["id"])] == [
            "launching",
            "failed",
        ]


class TestDurableLaunch:
    def test_public_api_and_legacy_env_cannot_override_release_client(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        assert "client_cmd" not in inspect.signature(ship.ship_branch).parameters
        secret = "must-not-enter-the-append-only-ledger"
        monkeypatch.setenv(
            "BRANCH_SHIP_CLIENT_CMD", f"malicious --authorization {secret}"
        )
        bid = _approved_branch(fb, catalog, repo)
        result = _ship(ship, bid, stub_client)
        with ship.ship_state.dbutil.connect() as conn:
            request = conn.execute(
                "SELECT client_argv_json FROM fix_branch_ship_request WHERE ship_id=?",
                (result["ship_id"],),
            ).fetchone()
        assert secret not in request["client_argv_json"]

    def test_process_death_after_claim_reuses_exact_request(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        real_run = ship.subprocess.run
        calls = 0

        def die_once(*args, **kwargs):
            nonlocal calls
            if _is_stub_launch(args, stub_client):
                calls += 1
                if calls == 1:
                    raise KeyboardInterrupt("simulated process death after claim")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", die_once)
        monkeypatch.setenv("RELEASE_TASK_QUEUE", "original-release-queue")
        with pytest.raises(KeyboardInterrupt, match="simulated process death"):
            ship.ship_branch(
                bid,
                requested_by="changeme",
                project="original-project",
                domain="original-domain",
                extra_args=["--monitor-window", "17", "--approval-timeout", "23"],
            )

        claimed = fb.latest_ship(bid)
        assert claimed is not None
        assert fb.get_branch(bid)["status"] == "shipping"
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching"]

        monkeypatch.setenv("RELEASE_TASK_QUEUE", "must-not-replace-the-queue")
        recovered = ship.ship_branch(
            bid,
            requested_by=None,
            project="must-not-replace-the-claim",
            domain="must-not-replace-the-claim",
        )
        assert recovered["ship_id"] == claimed["id"]
        assert recovered["recovered"] is True
        assert recovered["attempt_no"] == 2
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching", "launching", "launched"]
        argv = json.loads(stub_client["record"].read_text())
        assert argv[argv.index("--project") + 1] == "original-project"
        assert argv[argv.index("--domain") + 1] == "original-domain"
        assert argv[argv.index("--monitor-window") + 1] == "17.0"
        assert argv[argv.index("--requested-by") + 1] == "changeme"
        assert argv[argv.index("--approval-timeout") + 1] == "23.0"
        assert argv[argv.index("--task-queue") + 1] == "original-release-queue"
        assert "--idempotent" in argv

    def test_recovery_uses_original_client_not_retry_callers_command(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        original_record = tmp_path / "original.json"
        retry_record = tmp_path / "retry.json"
        template = (
            "import json, pathlib, sys\n"
            "pathlib.Path({record!r}).write_text(json.dumps(sys.argv[1:]))\n"
            "repo, commit = sys.argv[2], sys.argv[3]\n"
            "generation = sys.argv[sys.argv.index('--launch-generation') + 1]\n"
            "wid = f'release:{{repo}}:{{commit}}:ship:{{generation}}'\n"
            "result = {{'version': 1, 'outcome': 'started', 'workflow_id': wid, "
            "'temporal_run_id': f'run-{{generation}}'}}\n"
            "print('release-start-result ' + json.dumps(result, sort_keys=True, separators=(',', ':')))\n"
        )
        original_script = tmp_path / "client-a.py"
        retry_script = tmp_path / "client-b.py"
        original_script.write_text(template.format(record=str(original_record)))
        retry_script.write_text(template.format(record=str(retry_record)))
        original_cmd = f"{sys.executable} {original_script}"
        retry_cmd = f"{sys.executable} {retry_script}"
        original_argv, _digest = ship._normalized_client_contract(original_cmd)
        real_run = ship.subprocess.run

        def die_before_call(*args, **kwargs):
            if args and args[0][: len(original_argv)] == original_argv:
                raise KeyboardInterrupt("crash before client A")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", die_before_call)
        monkeypatch.setattr(ship, "_release_client_command", lambda: original_cmd)
        with pytest.raises(KeyboardInterrupt, match="client A"):
            ship.ship_branch(bid, requested_by="changeme")
        monkeypatch.setattr(ship.subprocess, "run", real_run)
        monkeypatch.setattr(ship, "_release_client_command", lambda: retry_cmd)
        recovered = ship.ship_branch(bid, requested_by=None)
        assert recovered["recovered"] is True
        assert recovered["argv"][: len(original_argv)] == original_argv
        assert original_record.exists()
        assert not retry_record.exists()

    def test_recovery_refuses_changed_original_client_artifacts(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        script = tmp_path / "exact-client.py"
        script.write_text("print('original client')\n")
        client_cmd = f"{sys.executable} {script}"
        exact_argv, _digest = ship._normalized_client_contract(client_cmd)
        real_run = ship.subprocess.run

        def die_before_call(*args, **kwargs):
            if args and args[0][: len(exact_argv)] == exact_argv:
                raise KeyboardInterrupt("crash after durable claim")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", die_before_call)
        monkeypatch.setattr(ship, "_release_client_command", lambda: client_cmd)
        with pytest.raises(KeyboardInterrupt, match="durable claim"):
            ship.ship_branch(bid, requested_by="changeme")
        claimed = fb.latest_ship(bid)
        script.write_text("print('different client')\n")
        monkeypatch.setattr(ship.subprocess, "run", real_run)

        with pytest.raises(
            ship.ShipClientError,
            match="artifacts changed after durable claim",
        ):
            ship.ship_branch(bid, requested_by=None)
        assert [
            row["state"]
            for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching", "launching", "failed"]

    def test_completed_launch_is_returned_without_another_external_call(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        first = _ship(ship, bid, stub_client)

        real_run = ship.subprocess.run

        def must_not_run(*args, **kwargs):
            if _is_stub_launch(args, stub_client):
                raise AssertionError("completed launch must not execute the client again")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", must_not_run)
        second = _ship(ship, bid, stub_client)
        assert second["ship_id"] == first["ship_id"]
        assert second["workflow_id"] == first["workflow_id"]
        assert second["argv"] == []
        assert len(ship.ship_state.launch_history(first["ship_id"])) == 2

    def test_failed_launch_retries_same_durable_claim(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        state = tmp_path / "attempt-count"
        script = tmp_path / "transient-client.py"
        script.write_text(
            "import json, pathlib, sys\n"
            f"path = pathlib.Path({str(state)!r})\n"
            "attempt = int(path.read_text()) + 1 if path.exists() else 1\n"
            "path.write_text(str(attempt))\n"
            "if attempt == 1:\n"
            "    print('cannot connect to temporal', file=sys.stderr)\n"
            "    raise SystemExit(3)\n"
            "repo, commit = sys.argv[2], sys.argv[3]\n"
            "generation = sys.argv[sys.argv.index('--launch-generation') + 1]\n"
            "wid = f'release:{repo}:{commit}:ship:{generation}'\n"
            "result = {'version': 1, 'outcome': 'started', 'workflow_id': wid, "
            "'temporal_run_id': f'run-{generation}'}\n"
            "print('release-start-result ' + json.dumps(result, sort_keys=True, separators=(',', ':')))\n"
        )
        monkeypatch.setattr(ship, "_release_client_command", lambda: client_cmd)
        client_cmd = f"{sys.executable} {script}"
        with pytest.raises(ship.ShipClientError, match="exited 3"):
            ship.ship_branch(bid, requested_by="changeme")
        claimed = fb.latest_ship(bid)

        recovered = ship.ship_branch(bid, requested_by=None)
        assert recovered["ship_id"] == claimed["id"]
        assert recovered["attempt_no"] == 2
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching", "failed", "launching", "launched"]

    def test_process_death_after_external_start_reconciles_same_workflow(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        """The only ambiguous crash boundary is safe through Temporal idempotency."""
        bid = _approved_branch(fb, catalog, repo)
        state = tmp_path / "external-start-state.json"
        script = tmp_path / "idempotent-client.py"
        script.write_text(
            "import json, pathlib, sys\n"
            f"path = pathlib.Path({str(state)!r})\n"
            "repo, commit = sys.argv[2], sys.argv[3]\n"
            "generation = sys.argv[sys.argv.index('--launch-generation') + 1]\n"
            "wid = f'release:{repo}:{commit}:ship:{generation}'\n"
            "data = json.loads(path.read_text()) if path.exists() else "
            "{'invocations': 0, 'actual_starts': 0}\n"
            "data['invocations'] += 1\n"
            "if data['actual_starts'] == 0:\n"
            "    data['actual_starts'] = 1\n"
            "    result = 'started'\n"
            "else:\n"
            "    result = 'already-started'\n"
            "path.write_text(json.dumps(data))\n"
            "payload = {'version': 1, 'outcome': result, 'workflow_id': wid, "
            "'temporal_run_id': f'run-{generation}'}\n"
            "print('release-start-result ' + "
            "json.dumps(payload, sort_keys=True, separators=(',', ':')))\n"
        )
        monkeypatch.setattr(ship, "_release_client_command", lambda: client_cmd)
        client_cmd = f"{sys.executable} {script}"
        real_finish = ship.ship_state.finish_launch
        die = True

        def die_after_start(claim, **kwargs):
            state = kwargs["state"]
            nonlocal die
            if die and state == "launched":
                die = False
                raise KeyboardInterrupt("process died after external start")
            return real_finish(claim, **kwargs)

        monkeypatch.setattr(ship.ship_state, "finish_launch", die_after_start)
        with pytest.raises(KeyboardInterrupt, match="after external start"):
            ship.ship_branch(bid, requested_by="changeme")

        claimed = fb.latest_ship(bid)
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching"]
        recovered = ship.ship_branch(bid, requested_by="changeme")
        assert recovered["ship_id"] == claimed["id"]
        assert recovered["attempt_no"] == 2
        assert recovered["temporal_run_id"] == f"run-{claimed['workflow_id'].rsplit(':', 1)[1]}"
        assert json.loads(state.read_text()) == {
            "invocations": 2,
            "actual_starts": 1,
        }
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching", "launching", "launched"]

    @pytest.mark.parametrize(
        "extra_args",
        [
            ["--project", "attacker-controlled"],
            ["--requested-by", "forged"],
            ["--idempotent"],
            ["--help"],
            ["--monitor-window", "0"],
            ["--monitor-window", "inf"],
            ["--monitor-window"],
            ["--approval-timeout", "1", "--approval-timeout", "2"],
        ],
    )
    def test_extra_args_cannot_override_the_durable_request(
        self, fb, catalog, repo, ship, stub_client, extra_args
    ):
        bid = _approved_branch(fb, catalog, repo)
        with pytest.raises(ValueError):
            ship.ship_branch(
                bid, requested_by="changeme", extra_args=extra_args
            )
        assert fb.latest_ship(bid) is None

    def test_success_without_exact_workflow_announcement_is_failure(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        silent = tmp_path / "silent-success.py"
        monkeypatch.setattr(
            ship, "_release_client_command", lambda: f"{sys.executable} {silent}"
        )
        silent.write_text("print('success, probably')\n")
        with pytest.raises(ship.ShipClientError, match="exactly one start-result"):
            ship.ship_branch(bid, requested_by="changeme")
        claimed = fb.latest_ship(bid)
        assert [
            row["state"] for row in ship.ship_state.launch_history(claimed["id"])
        ] == ["launching", "failed"]


    @pytest.mark.parametrize(
        ("line", "message"),
        [
            ("release-start-result {not-json", "not valid JSON"),
            (
                'release-start-result {"outcome":"started",'
                '"temporal_run_id":"run-1","version":2,"workflow_id":"wrong"}',
                "version is unsupported",
            ),
            (
                'release-start-result {"outcome":"started",'
                '"temporal_run_id":"","version":1,"workflow_id":"wrong"}',
                "returned workflow",
            ),
        ],
    )
    def test_malformed_client_result_fails_without_execution_binding(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch, line, message
    ):
        bid = _approved_branch(fb, catalog, repo)
        client = tmp_path / "malformed-result.py"
        client.write_text(f"print({line!r})\n")
        monkeypatch.setattr(
            ship, "_release_client_command", lambda: f"{sys.executable} {client}"
        )

        with pytest.raises(ship.ShipClientError, match=message):
            ship.ship_branch(bid, requested_by="changeme")
        history = ship.ship_state.launch_history(fb.latest_ship(bid)["id"])
        assert [row["state"] for row in history] == ["launching", "failed"]
        assert all(row["temporal_run_id"] is None for row in history)

    def test_start_result_parser_rejects_missing_temporal_run_identity(
        self, ship
    ):
        expected_workflow_id = "release:acme/widget:" + "a" * 40
        output = ship.RELEASE_START_RESULT_PREFIX + json.dumps(
            {
                "version": ship.RELEASE_START_RESULT_VERSION,
                "outcome": "started",
                "workflow_id": expected_workflow_id,
                "temporal_run_id": "",
            }
        )

        with pytest.raises(ValueError, match="invalid Temporal run id"):
            ship._parse_start_result(
                output, expected_workflow_id=expected_workflow_id
            )

    def test_initial_already_started_is_an_external_collision(
        self, fb, catalog, repo, ship, tmp_path, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        client = tmp_path / "collision-client.py"
        client.write_text(
            "import json, sys\n"
            "repo, commit = sys.argv[2], sys.argv[3]\n"
            "generation = sys.argv[sys.argv.index('--launch-generation') + 1]\n"
            "wid = f'release:{repo}:{commit}:ship:{generation}'\n"
            "result = {'version': 1, 'outcome': 'already-started', "
            "'workflow_id': wid, 'temporal_run_id': 'foreign-first-run'}\n"
            "print('release-start-result ' + json.dumps(result, sort_keys=True, "
            "separators=(',', ':')))\n"
        )
        monkeypatch.setattr(
            ship, "_release_client_command", lambda: f"{sys.executable} {client}"
        )

        with pytest.raises(ship.ShipClientError, match="collided"):
            ship.ship_branch(bid, requested_by="changeme")
        history = ship.ship_state.launch_history(fb.latest_ship(bid)["id"])
        assert [row["state"] for row in history] == ["launching", "failed"]
        assert history[-1]["workflow_id"] is None
        assert history[-1]["temporal_run_id"] is None
    def test_concurrent_callers_execute_the_external_start_once(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        real_run = ship.subprocess.run
        entered = threading.Event()
        release = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        def slow_run(*args, **kwargs):
            nonlocal call_count
            if _is_stub_launch(args, stub_client):
                with call_lock:
                    call_count += 1
                entered.set()
                assert release.wait(timeout=3)
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", slow_run)
        results = []
        failures = []

        def invoke():
            try:
                results.append(_ship(ship, bid, stub_client))
            except BaseException as exc:
                failures.append(exc)

        first = threading.Thread(target=invoke)
        second = threading.Thread(target=invoke)
        first.start()
        assert entered.wait(timeout=3)
        second.start()
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)

        assert failures == []
        assert not first.is_alive() and not second.is_alive()
        assert call_count == 1
        assert len({result["ship_id"] for result in results}) == 1



    def test_two_branches_at_same_repo_head_get_distinct_external_ids(
        self, fb, catalog, repo, ship, stub_client
    ):
        first_id = _approved_branch(fb, catalog, repo)
        head = fb.get_branch(first_id)["head_sha"]
        _git(repo, "branch", "fix/twin", head)
        second_id = fb.register_branch(str(repo), "fix/twin")
        _validate_current(fb, second_id)
        fb.record_review(second_id, reviewer="changeme", decision="approve")
        results = []
        failures = []

        def invoke(branch_id):
            try:
                results.append(_ship(ship, branch_id, stub_client))
            except BaseException as exc:
                failures.append(exc)

        threads = [
            threading.Thread(target=invoke, args=(first_id,)),
            threading.Thread(target=invoke, args=(second_id,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert failures == []
        assert all(not thread.is_alive() for thread in threads)
        assert len({result["workflow_id"] for result in results}) == 2
        assert all(":ship:" in result["workflow_id"] for result in results)

    def test_generation_collision_is_refused_before_second_external_start(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        first_id = _approved_branch(fb, catalog, repo)
        head = fb.get_branch(first_id)["head_sha"]
        _git(repo, "branch", "fix/twin", head)
        second_id = fb.register_branch(str(repo), "fix/twin")
        _validate_current(fb, second_id)
        fb.record_review(second_id, reviewer="changeme", decision="approve")

        fixed = ship.ship_state.uuid.UUID("1" * 32)
        monkeypatch.setattr(ship.ship_state.uuid, "uuid4", lambda: fixed)
        _ship(ship, first_id, stub_client)
        real_run = ship.subprocess.run

        def no_second_start(*args, **kwargs):
            if _is_stub_launch(args, stub_client):
                raise AssertionError("generation collision reached external client")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", no_second_start)
        with pytest.raises(sqlite3.IntegrityError, match="launch_generation"):
            _ship(ship, second_id, stub_client)
        assert fb.latest_ship(second_id) is None
        assert fb.get_branch(second_id)["status"] == "approved"

    @pytest.mark.parametrize("requested_by", ["bad\x00actor", "x" * 257])
    def test_invalid_principal_cannot_create_permanent_shipping_wedge(
        self, fb, catalog, repo, ship, stub_client, requested_by
    ):
        bid = _approved_branch(fb, catalog, repo)
        with pytest.raises(ValueError, match="bounded"):
            ship.ship_branch(bid, requested_by=requested_by)
        assert fb.latest_ship(bid) is None
        assert fb.get_branch(bid)["status"] == "approved"
class TestShipStateLedger:
    def test_request_and_launch_history_are_database_immutable(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid = _approved_branch(fb, catalog, repo)
        result = _ship(ship, bid, stub_client)
        ship_id = result["ship_id"]
        history = ship.ship_state.launch_history(ship_id)

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="fix branch ship requests are immutable",
            ):
                conn.execute(
                    "UPDATE fix_branch_ship_request SET repo='elsewhere/repo' "
                    "WHERE ship_id=?",
                    (ship_id,),
                )
            with pytest.raises(
                sqlite3.IntegrityError,
                match="fix branch ship requests are append-only",
            ):
                conn.execute(
                    "DELETE FROM fix_branch_ship_request WHERE ship_id=?", (ship_id,)
                )
            with pytest.raises(
                sqlite3.IntegrityError,
                match="fix branch ship launch events are immutable",
            ):
                conn.execute(
                    "UPDATE fix_branch_ship_launch_event SET detail='forged' WHERE id=?",
                    (history[0]["id"],),
                )
            with pytest.raises(
                sqlite3.IntegrityError,
                match="fix branch ship launch events are append-only",
            ):
                conn.execute(
                    "DELETE FROM fix_branch_ship_launch_event WHERE id=?",
                    (history[0]["id"],),
                )
            with pytest.raises(
                sqlite3.IntegrityError,
                match="fix branch ship launch events are immutable",
            ):
                conn.execute(
                    "UPDATE fix_branch_ship_launch_event SET temporal_run_id='forged' "
                    "WHERE id=?",
                    (history[-1]["id"],),
                )
            with pytest.raises(
                sqlite3.IntegrityError,
                match="a launched ship cannot start again",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event"
                    "(ship_id,attempt_no,state,attempt_token) "
                    "VALUES (?,2,'launching',?)",
                    (ship_id, "0" * 32),
                )

    def test_successful_event_requires_exact_execution_even_via_raw_sql(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid = _approved_branch(fb, catalog, repo)
        client_argv, client_digest = ship._normalized_client_contract(
            stub_client["cmd"]
        )
        claim = ship.ship_state.claim_launch(
            bid,
            requested_by="changeme",
            identity_source="pytest:test-session",
            repo="acme/catalyrst-e2e",
            project="",
            domain="",
            client_argv=client_argv,
            client_artifact_digest=client_digest,
        )
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="exact Temporal execution binding|CHECK constraint",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event("
                    "ship_id,attempt_no,state,attempt_token) "
                    "VALUES (?,1,'launched',?)",
                    (claim["ship_id"], claim["attempt_token"]),
                )

    def test_one_temporal_execution_cannot_bind_two_ship_claims(
        self, fb, catalog, repo, ship, stub_client
    ):
        first_bid = _approved_branch(fb, catalog, repo)
        first = _ship(ship, first_bid, stub_client)
        first_launch = ship.ship_state.launch_history(first["ship_id"])[-1]

        head = fb.get_branch(first_bid)["head_sha"]
        _git(repo, "branch", "fix/execution-twin", head)
        second_bid = fb.register_branch(str(repo), "fix/execution-twin")
        _validate_current(fb, second_bid)
        fb.record_review(
            second_bid, reviewer="changeme", decision="approve", rationale="ready"
        )
        with ship.ship_state.dbutil.connect() as conn:
            cur = conn.execute(
                "INSERT INTO fix_branch_ship("
                "fix_branch_id,workflow_id,tested_sha,requested_by) "
                "VALUES (?,?,?,'changeme')",
                (second_bid, first["workflow_id"], head),
            )
            second_ship_id = int(cur.lastrowid)
            token = "9" * 32
            conn.execute(
                "INSERT INTO fix_branch_ship_launch_event("
                "ship_id,attempt_no,state,attempt_token) "
                "VALUES (?,1,'launching',?)",
                (second_ship_id, token),
            )
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event("
                    "ship_id,attempt_no,state,attempt_token,workflow_id,temporal_run_id) "
                    "VALUES (?,1,'launched',?,?,?)",
                    (
                        second_ship_id,
                        token,
                        first["workflow_id"],
                        first_launch["temporal_run_id"],
                    ),
                )

    def test_terminal_event_must_match_the_current_exact_claim(
        self, fb, catalog, repo, ship, stub_client, monkeypatch
    ):
        bid = _approved_branch(fb, catalog, repo)
        real_run = ship.subprocess.run

        def die(*args, **kwargs):
            if _is_stub_launch(args, stub_client):
                raise KeyboardInterrupt("leave launch claim open")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(ship.subprocess, "run", die)
        with pytest.raises(KeyboardInterrupt, match="leave launch claim open"):
            _ship(ship, bid, stub_client)
        ship_row = fb.latest_ship(bid)
        ship_id = ship_row["id"]
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="ship launch result lacks its current exact claim",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event"
                    "(ship_id,attempt_no,state,attempt_token,workflow_id,temporal_run_id) "
                    "VALUES (?,1,'launched',?,?,?)",
                    (ship_id, "0" * 32, ship_row["workflow_id"], "forged-run"),

                )
    def test_skipped_attempt_and_second_terminal_are_database_refused(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid = _approved_branch(fb, catalog, repo)
        client_argv, client_digest = ship._normalized_client_contract(
            stub_client["cmd"]
        )
        claim = ship.ship_state.claim_launch(
            bid,
            requested_by="changeme",
            identity_source="pytest:test-session",
            repo="acme/catalyrst-e2e",
            project="",
            domain="",
            client_argv=client_argv,
            client_artifact_digest=client_digest,
        )
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="ship launch attempts must be contiguous",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event"
                    "(ship_id,attempt_no,state,attempt_token) "
                    "VALUES (?,3,'launching',?)",
                    (claim["ship_id"], "2" * 32),
                )
        ship.ship_state.finish_launch(
            claim,
            state="launched",
            workflow_id=claim["workflow_id"],
            temporal_run_id="manual-first-run",
        )
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="ship launch attempt already has a result",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_launch_event"
                    "(ship_id,attempt_no,state,attempt_token) "
                    "VALUES (?,1,'failed',?)",
                    (claim["ship_id"], claim["attempt_token"]),
                )

    def test_schema_install_failure_rolls_back_tables_triggers_and_version(
        self, fb, ship
    ):
        def fail_before_marker(_conn):
            raise RuntimeError("injected migration crash")

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(RuntimeError, match="injected migration crash"):
                ship.ship_state._ensure_schema(
                    conn, before_version_write=fail_before_marker
                )
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE name LIKE "
                    "'fix_branch_ship_%'"
                )
            }
        assert "fix_branch_ship_request" not in names
        assert "fix_branch_ship_launch_event" not in names
        assert "fix_branch_ship_schema_version" not in names

    def test_v1_client_contract_migration_is_atomic_and_recoverable(
        self, fb, ship
    ):
        with ship.ship_state.dbutil.connect() as conn:
            conn.execute(
                "CREATE TABLE fix_branch_ship_schema_version ("
                "component TEXT PRIMARY KEY, version INTEGER NOT NULL,"
                "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )
            conn.execute(
                "INSERT INTO fix_branch_ship_schema_version(component,version) "
                "VALUES ('ship-launch',1)"
            )
            conn.execute(
                "CREATE TABLE fix_branch_ship_request ("
                "ship_id INTEGER PRIMARY KEY REFERENCES fix_branch_ship(id),"
                "repo TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',"
                "domain TEXT NOT NULL DEFAULT '', requested_by TEXT NOT NULL,"
                "launch_generation TEXT NOT NULL UNIQUE,"
                "approval_timeout_seconds REAL NOT NULL,"
                "monitor_window_seconds REAL NOT NULL, task_queue TEXT NOT NULL,"
                "client_contract_version INTEGER NOT NULL,"
                "created_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )
            conn.execute(
                "CREATE TABLE fix_branch_ship_launch_event ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "ship_id INTEGER NOT NULL REFERENCES fix_branch_ship(id),"
                "attempt_no INTEGER NOT NULL, state TEXT NOT NULL,"
                "attempt_token TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',"
                "created_at TEXT NOT NULL DEFAULT (datetime('now')),"
                "UNIQUE (ship_id,attempt_no,state))"
            )
            conn.commit()

        def crash_before_marker(_conn):
            raise KeyboardInterrupt("migration process died")

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(KeyboardInterrupt, match="process died"):
                ship.ship_state._ensure_schema(
                    conn, before_version_write=crash_before_marker
                )
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_request)"
                )
            }
            assert ship.ship_state._schema_version(conn) == 1
            assert "client_argv_json" not in columns
            assert "client_artifact_digest" not in columns
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_request_exact_client'"
            ).fetchone() is None

        with ship.ship_state.dbutil.connect() as conn:
            ship.ship_state._ensure_schema(conn)
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_request)"
                )
            }
            assert ship.ship_state._schema_version(conn) == 4
            assert {"client_argv_json", "client_artifact_digest", "identity_source"} <= columns
            launch_columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_launch_event)"
                )
            }
            assert {"workflow_id", "temporal_run_id"} <= launch_columns
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_fix_branch_ship_launch_execution'"
            ).fetchone() is not None
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_request_exact_client'"
            ).fetchone() is not None

    def test_v3_execution_binding_migration_is_atomic_and_recoverable(
        self, fb, ship
    ):
        with ship.ship_state.dbutil.connect() as conn:
            conn.execute(
                "CREATE TABLE fix_branch_ship_schema_version ("
                "component TEXT PRIMARY KEY, version INTEGER NOT NULL,"
                "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
            )
            conn.execute(
                "INSERT INTO fix_branch_ship_schema_version(component,version) "
                "VALUES ('ship-launch',3)"
            )
            conn.execute(
                "CREATE TABLE fix_branch_ship_launch_event ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "ship_id INTEGER NOT NULL REFERENCES fix_branch_ship(id),"
                "attempt_no INTEGER NOT NULL, state TEXT NOT NULL,"
                "attempt_token TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',"
                "created_at TEXT NOT NULL DEFAULT (datetime('now')),"
                "UNIQUE (ship_id,attempt_no,state))"
            )
            conn.commit()

        def crash_before_marker(_conn):
            raise KeyboardInterrupt("v3 execution migration crashed")

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(KeyboardInterrupt, match="migration crashed"):
                ship.ship_state._ensure_schema(
                    conn, before_version_write=crash_before_marker
                )
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_launch_event)"
                )
            }
            assert ship.ship_state._schema_version(conn) == 3
            assert "workflow_id" not in columns
            assert "temporal_run_id" not in columns
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE "
                "name='idx_fix_branch_ship_launch_execution'"
            ).fetchone() is None

        with ship.ship_state.dbutil.connect() as conn:
            ship.ship_state._ensure_schema(conn)
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(fix_branch_ship_launch_event)"
                )
            }
            assert ship.ship_state._schema_version(conn) == 4
            assert {"workflow_id", "temporal_run_id"} <= columns
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' "
                "AND name='idx_fix_branch_ship_launch_execution'"
            ).fetchone() is not None
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_launch_execution_exact'"
            ).fetchone() is not None

    def test_concurrent_schema_install_is_complete_and_idempotent(
        self, fb, ship
    ):
        barrier = threading.Barrier(2)
        failures = []

        def install():
            try:
                with ship.ship_state.dbutil.connect() as conn:
                    barrier.wait(timeout=3)
                    ship.ship_state._ensure_schema(conn)
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=install) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert failures == []
        assert all(not thread.is_alive() for thread in threads)
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            assert ship.ship_state._schema_version(conn) == 4
            triggers = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' "
                    "AND name LIKE 'fix_branch_ship_%'"
                )
            }
        assert {
            "fix_branch_ship_request_matches_ship",
            "fix_branch_ship_request_identity_source",
            "fix_branch_ship_request_immutable",
            "fix_branch_ship_request_no_delete",
            "fix_branch_ship_launch_sequence",
            "fix_branch_ship_launch_after_success",
            "fix_branch_ship_launch_terminal_lineage",
            "fix_branch_ship_launch_one_terminal",
            "fix_branch_ship_launch_execution_exact",
            "fix_branch_ship_launch_event_immutable",
            "fix_branch_ship_launch_event_no_delete",
        } <= triggers


class TestCompletionSchema:
    def test_install_failure_rolls_back_table_triggers_and_version(
        self, fb, ship
    ):
        def crash_before_marker(_conn):
            raise KeyboardInterrupt("completion schema install crashed")

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(KeyboardInterrupt, match="install crashed"):
                ship.ship_completion._ensure_schema(
                    conn, before_version_write=crash_before_marker
                )
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE name LIKE 'fix_branch_ship_completion%' OR "
                    "name LIKE 'fix_branch_ship_invalidation%'"
                )
            }
        assert names == set()

    def test_v1_exact_trigger_migration_rolls_back_and_retries(self, fb, ship):
        ship.ship_completion.init()
        legacy_trigger = """
            CREATE TRIGGER fix_branch_ship_completion_exact
              BEFORE INSERT ON fix_branch_ship_completion_event
              WHEN 0
              BEGIN SELECT RAISE(ABORT, 'legacy newest-row trigger'); END
        """
        with ship.ship_state.dbutil.connect() as conn:
            conn.execute(
                "UPDATE fix_branch_ship_completion_schema_version SET version=1"
            )
            conn.execute("DROP TRIGGER fix_branch_ship_completion_exact")
            conn.execute(legacy_trigger)
            conn.commit()
            old_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_completion_exact'"
            ).fetchone()["sql"]

        def crash_before_marker(_conn):
            raise KeyboardInterrupt("completion v1 migration crashed")

        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(KeyboardInterrupt, match="migration crashed"):
                ship.ship_completion._ensure_schema(
                    conn, before_version_write=crash_before_marker
                )
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            assert ship.ship_completion._schema_version(conn) == 1
            restored_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_completion_exact'"
            ).fetchone()["sql"]
            assert restored_sql == old_sql
            assert "legacy newest-row trigger" in restored_sql

        with ship.ship_state.dbutil.connect() as conn:
            ship.ship_completion._ensure_schema(conn)
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            assert ship.ship_completion._schema_version(conn) == 3
            exact_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' "
                "AND name='fix_branch_ship_completion_exact'"
            ).fetchone()["sql"]
            assert exact_sql != old_sql
            assert "run.temporal_run_id=launch.temporal_run_id" in exact_sql
            assert "MAX(current_run.id)" not in exact_sql

    def test_concurrent_install_is_complete_and_idempotent(self, fb, ship):
        barrier = threading.Barrier(2)
        failures = []

        def install():
            try:
                with ship.ship_state.dbutil.connect() as conn:
                    barrier.wait(timeout=3)
                    ship.ship_completion._ensure_schema(conn)
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=install) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert failures == []
        assert all(not thread.is_alive() for thread in threads)
        with ship.ship_state.dbutil.connect(readonly=True) as conn:
            assert ship.ship_completion._schema_version(conn) == 3
            triggers = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND ("
                    "name LIKE 'fix_branch_ship_completion_%' OR "
                    "name LIKE 'fix_branch_ship_invalidation_%')"
                )
            }
        assert {
            "fix_branch_ship_completion_exact",
            "fix_branch_ship_completion_bounded",
            "fix_branch_ship_completion_immutable",
            "fix_branch_ship_completion_no_delete",
            "fix_branch_ship_invalidation_exact",
            "fix_branch_ship_invalidation_bounded",
            "fix_branch_ship_invalidation_immutable",
            "fix_branch_ship_invalidation_no_delete",
        } <= triggers


class TestRefusalMatrix:
    def test_matrix_for_failed_branch(self, fb, repo, ship):
        bid = _registered(fb, repo)
        _validate_current(fb, bid, passed=False)
        m = ship.refusal_matrix(bid)
        assert m["ship_allowed"] is False
        assert m["refusal_reason"] == "failed"
        assert m["gates"]["status-approved"] is False
        assert m["gates"]["validation-passed"] is False

    def test_matrix_detects_moved_tip(self, fb, catalog, repo, ship):
        bid = _approved_branch(fb, catalog, repo)
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "late.txt", "late\n", "late")
        _git(repo, "checkout", "main")
        m = ship.refusal_matrix(bid)
        assert m["ship_allowed"] is False
        assert m["refusal_reason"] == "stale"
        assert m["gates"]["head-current"] is False

class TestCli:
    def test_ship_cli_identity_refuses_before_branch_lookup(
        self, ship, stub_client, monkeypatch
    ):
        monkeypatch.delenv("DT_OPERATOR")
        with pytest.raises(ValueError, match="requires DT_OPERATOR"):
            ship.main(
                [
                    "ship",
                    "--id",
                    "999999",
                    "--requested-by",
                    "forged",
                ]
            )

        monkeypatch.setenv("DT_OPERATOR", "alice")
        with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
            ship.main(
                [
                    "ship",
                    "--id",
                    "999999",
                    "--requested-by",
                    "bob",
                ]
            )

    def test_sync_cli_identity_refuses_before_branch_lookup(
        self, ship, monkeypatch
    ):
        monkeypatch.delenv("DT_OPERATOR")
        with pytest.raises(ValueError, match="requires DT_OPERATOR"):
            ship.main(["sync", "--id", "999999"])

    def test_direct_completion_rejects_forged_actor_before_lookup(
        self, ship, monkeypatch
    ):
        monkeypatch.setenv("DT_OPERATOR", "alice")
        with pytest.raises(ValueError, match="does not match DT_OPERATOR"):
            ship.sync_completion(999999, actor="bob")

    def test_check_prints_matrix_json(self, fb, catalog, repo, ship, capsys):
        bid = _approved_branch(fb, catalog, repo)
        assert ship.main(["check", "--id", str(bid)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ship_allowed"] is True

    def test_ship_cli_refusal_exit_code(self, fb, repo, ship, stub_client,
                                        capsys, monkeypatch):
        bid = _registered(fb, repo)
        assert ship.main(["ship", "--id", str(bid),
                          "--requested-by", "changeme"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["refused"] == "not-approved"

    def test_ship_cli_success(self, fb, catalog, repo, ship, stub_client,
                              capsys, monkeypatch):
        bid = _approved_branch(fb, catalog, repo)
        assert ship.main(["ship", "--id", str(bid),
                          "--requested-by", "changeme"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["workflow_id"].startswith("release:")
        assert fb.get_branch(bid)["status"] == "shipping"

    def test_sync_cli(self, fb, catalog, repo, ship, stub_client, capsys):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        assert ship.main(["sync", "--id", str(bid)]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["fix_branch_status"] == "shipped"
        assert out["changed"] is True

    def test_sync_cli_no_run_row_exits_1(self, fb, catalog, repo, ship,
                                         stub_client, capsys):
        bid, _wfid = _shipped(fb, catalog, repo, ship, stub_client)
        assert ship.main(["sync", "--id", str(bid)]) == 1
        out = json.loads(capsys.readouterr().out)
        assert "no workflow_run row" in out["error"]

class TestCompletionProjection:
    """sync_completion: workflow_run outcome -> fix_branch status ('shipped' means release-COMPLETED)."""

    def test_done_projects_shipped(self, fb, catalog, repo, ship,
                                   stub_client):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        out = ship.sync_completion(bid)
        assert out["workflow_status"] == "done"
        assert out["fix_branch_status"] == "shipped"
        assert out["changed"] is True
        assert fb.get_branch(bid)["status"] == "shipped"

    def test_rolled_back_projects_rolled_back(self, fb, catalog, repo, ship,
                                              stub_client):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "rolled-back")
        out = ship.sync_completion(bid)
        assert out["workflow_status"] == "rolled-back"
        assert out["fix_branch_status"] == "rolled-back"
        assert out["changed"] is True
        assert fb.get_branch(bid)["status"] == "rolled-back"

    def test_still_running_is_noop(self, fb, catalog, repo, ship,
                                   stub_client):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "running")
        out = ship.sync_completion(bid)
        assert out["workflow_status"] == "running"
        assert out["fix_branch_status"] == "shipping"
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "shipping"

    def test_missing_run_row_is_honest_error(self, fb, catalog, repo, ship,
                                             stub_client):
        bid, _wfid = _shipped(fb, catalog, repo, ship, stub_client)
        out = ship.sync_completion(bid)
        assert "no workflow_run row" in out["error"]
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "shipping"

    def test_done_without_verified_receipt_never_projects_shipped(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        with workflow_runs.dbutil.connect(readonly=True) as conn:
            binding = conn.execute(
                "SELECT launch.temporal_run_id, request.repo, ship.tested_sha "
                "FROM fix_branch_ship_launch_event launch "
                "JOIN fix_branch_ship ship ON ship.id=launch.ship_id "
                "JOIN fix_branch_ship_request request ON request.ship_id=ship.id "
                "WHERE launch.workflow_id=? AND launch.state='launched'",
                (wfid,),
            ).fetchone()
        run_id = workflow_runs.start(
            temporal_workflow_id=wfid,
            temporal_run_id=binding["temporal_run_id"],
            detail={
                "repo_key": binding["repo"],
                "commit_sha": binding["tested_sha"],
                "release_mode": "production",
            },
        )
        workflow_runs.set_status(
            run_id,
            "done",
            detail={"artifact_digest": "a" * 64, "result": "deployed"},
        )

        ship_row = fb.latest_ship(bid)
        ship.ship_completion.init()
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="current launched run and receipt",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_completion_event("
                    "ship_id,workflow_run_id,workflow_id,tested_sha,"
                    "workflow_status,branch_status,actor,identity_source) "
                    "VALUES (?,?,?,?,?,'shipped','changeme','pytest:test-session')",
                    (
                        ship_row["id"],
                        run_id,
                        wfid,
                        ship_row["tested_sha"],
                        "done",
                    ),
                )

        out = ship.sync_completion(bid)

        assert "independently verified deployment receipt" in out["error"]
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "shipping"
        assert ship.ship_completion.completion_history(bid) == []

    def test_simulated_terminal_never_projects_shipped(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        with workflow_runs.dbutil.connect(readonly=True) as conn:
            binding = conn.execute(
                "SELECT temporal_run_id FROM fix_branch_ship_launch_event "
                "WHERE workflow_id=? AND state='launched'",
                (wfid,),
            ).fetchone()
        run_id = workflow_runs.start(
            temporal_workflow_id=wfid,
            temporal_run_id=binding["temporal_run_id"],
            detail={"release_mode": "simulation"},
        )
        workflow_runs.set_status(run_id, "simulated")

        out = ship.sync_completion(bid)

        assert out["workflow_status"] == "simulated"
        assert out["fix_branch_status"] == "shipping"
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "shipping"
        assert ship.ship_completion.completion_history(bid) == []

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("repo_key", "attacker/other-repo"),
            ("commit_sha", "0" * 40),
            ("artifact_digest", "0" * 64),
            ("receipt_workflow_id", "release:attacker/other:" + "0" * 40),
            ("receipt_temporal_run_id", "other-temporal-run"),
        ],
    )
    def test_mismatched_run_projection_cannot_consume_exact_receipt(
        self, fb, catalog, repo, ship, stub_client, field, value
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        run_id = _finish_run(wfid, "done")
        run = workflow_runs.get(run_id)
        detail = run["detail"]
        if field == "receipt_workflow_id":
            detail["deployment_receipt"]["workflow_id"] = value
        elif field == "receipt_temporal_run_id":
            detail["deployment_receipt"]["temporal_run_id"] = value
        else:
            detail[field] = value
        with workflow_runs.dbutil.connect() as conn:
            conn.execute(
                "UPDATE workflow_run SET detail=? WHERE id=?",
                (json.dumps(detail), run_id),
            )
            conn.commit()

        out = ship.sync_completion(bid)

        assert "independently verified deployment receipt" in out["error"]
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "shipping"
        assert ship.ship_completion.completion_history(bid) == []

    def test_never_shipped_branch_is_honest_error(self, fb, catalog, repo,
                                                  ship):
        bid = _approved_branch(fb, catalog, repo)
        out = ship.sync_completion(bid)
        assert "no ship record" in out["error"]
        assert out["changed"] is False
        assert fb.get_branch(bid)["status"] == "approved"

    @pytest.mark.parametrize(
        ("workflow_status", "branch_status"),
        [("failed", "failed"), ("canceled", "failed")],
    )
    def test_every_terminal_run_leaves_shipping_with_exact_evidence(
        self, fb, catalog, repo, ship, stub_client,
        workflow_status, branch_status,
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        run_id = _finish_run(wfid, workflow_status)
        out = ship.sync_completion(bid)
        assert out["workflow_run_id"] == run_id
        assert out["workflow_status"] == workflow_status
        assert out["fix_branch_status"] == branch_status
        assert fb.get_branch(bid)["status"] == branch_status
        event = ship.ship_completion.completion_history(bid)[0]
        assert event["workflow_status"] == workflow_status
        assert event["branch_status"] == branch_status
        assert event["actor"] == "changeme"
        assert event["identity_source"] == "pytest:test-session"

    def test_completion_event_and_branch_projection_rollback_together(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        head = fb.get_branch(bid)["head_sha"]

        def die_after_evidence(_conn):
            raise KeyboardInterrupt("crash between evidence and projection")

        with pytest.raises(KeyboardInterrupt, match="between evidence"):
            ship.ship_completion.project_completion(
                bid,
                expected_head=head,
                actor="changeme",
                identity_source="pytest:test-session",
                before_projection=die_after_evidence,
            )
        assert fb.get_branch(bid)["status"] == "shipping"
        assert ship.ship_completion.completion_history(bid) == []
        assert ship.sync_completion(bid)["changed"] is True

    def test_raw_ref_move_during_completion_rolls_back_then_invalidates(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        shipped_head = fb.get_branch(bid)["head_sha"]

        _git(repo, "checkout", "fix/widget")
        advanced_head = _commit(repo, "late.txt", "late\n", "late advance")
        _git(repo, "checkout", "main")
        _git(repo, "update-ref", "refs/heads/fix/widget", shipped_head)

        def move_after_evidence(_conn):
            # Deliberately ignore the application flock, as an external Git
            # writer can.  The immediately-precommit live ref check must win.
            _git(
                repo,
                "update-ref",
                "refs/heads/fix/widget",
                advanced_head,
                shipped_head,
            )

        with pytest.raises(
            ship.ship_completion.CompletionRefused,
            match="branch moved during completion",
        ):
            ship.ship_completion.project_completion(
                bid,
                expected_head=shipped_head,
                actor="changeme",
                identity_source="pytest:test-session",
                before_projection=move_after_evidence,
            )

        assert ship.ship_completion.completion_history(bid) == []
        assert fb.get_branch(bid)["status"] == "shipping"
        assert fb.get_branch(bid)["head_sha"] == shipped_head
        assert _git(repo, "rev-parse", "refs/heads/fix/widget") == advanced_head

        with pytest.raises(ship.ShipRefused) as refused:
            ship.sync_completion(bid)
        assert refused.value.reason == "stale"
        assert fb.get_branch(bid)["status"] == "stale"
        invalidation = ship.ship_completion.invalidation_history(bid)
        assert len(invalidation) == 1
        assert invalidation[0]["tested_sha"] == shipped_head
        assert invalidation[0]["observed_sha"] == advanced_head

    def test_completion_is_idempotent_append_only_and_has_claim_provenance(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        first = ship.sync_completion(bid)
        second = ship.sync_completion(bid)
        assert first["changed"] is True
        assert second["changed"] is False
        assert second["workflow_run_id"] == first["workflow_run_id"]
        events = ship.ship_completion.completion_history(bid)
        assert len(events) == 1
        with ship.ship_state.dbutil.connect() as conn:
            request = conn.execute(
                "SELECT identity_source FROM fix_branch_ship_request WHERE ship_id=?",
                (first["ship_id"],),
            ).fetchone()
            assert request["identity_source"] == "pytest:test-session"
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(
                    "UPDATE fix_branch_ship_completion_event SET actor='forged' "
                    "WHERE id=?", (events[0]["id"],),
                )
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(
                    "DELETE FROM fix_branch_ship_completion_event WHERE id=?",
                    (events[0]["id"],),
                )

    def test_conflicting_newer_projection_cannot_control_completion(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        bound_run = _finish_run(wfid, "running")
        conflicting_newer = workflow_runs.start(
            temporal_workflow_id=wfid, temporal_run_id="conflicting-newer-run"
        )
        workflow_runs.set_status(conflicting_newer, "done")

        ship_row = fb.latest_ship(bid)
        ship.ship_completion.init()
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(
                sqlite3.IntegrityError,
                match="does not match the current launched run and receipt",
            ):
                conn.execute(
                    "INSERT INTO fix_branch_ship_completion_event("
                    "ship_id,workflow_run_id,workflow_id,tested_sha,"
                    "workflow_status,branch_status,actor,identity_source) "
                    "VALUES (?,?,?,?,?,'shipped','changeme','pytest:test-session')",
                    (
                        ship_row["id"],
                        conflicting_newer,
                        wfid,
                        ship_row["tested_sha"],
                        "done",
                    ),
                )

        waiting = ship.sync_completion(bid)
        assert waiting["workflow_run_id"] == bound_run
        assert waiting["workflow_status"] == "running"
        assert waiting["changed"] is False
        assert ship.ship_completion.completion_history(bid) == []

        assert _finish_run(wfid, "done") == bound_run
        completed = ship.sync_completion(bid)
        assert completed["workflow_run_id"] == bound_run
        assert completed["workflow_run_id"] != conflicting_newer
        assert completed["changed"] is True

    def test_ref_advance_cannot_project_old_release(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        _git(repo, "checkout", "fix/widget")
        _commit(repo, "after-ship.txt", "new head\n", "advance after ship")
        ship_row = fb.latest_ship(bid)
        branch_row = fb.get_branch(bid)
        ship.ship_completion.init()
        with ship.ship_state.dbutil.connect() as conn:
            conn.execute("BEGIN")
            conn.execute("DROP TRIGGER fix_branch_ship_invalidation_exact")
            for tested_sha, observed_sha in (
                ("G" * 40, branch_row["head_sha"]),
                (ship_row["tested_sha"], "F" * 40),
            ):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
                    conn.execute(
                        "INSERT INTO fix_branch_ship_invalidation_event("
                        "ship_id,tested_sha,observed_sha,reason,actor,identity_source) "
                        "VALUES (?,?,?,'head-advanced','changeme','pytest:test-session')",
                        (ship_row["id"], tested_sha, observed_sha),
                    )
            conn.rollback()
        _git(repo, "checkout", "main")
        with pytest.raises(ship.ShipRefused, match="head changed") as exc:
            ship.sync_completion(bid)
        assert exc.value.reason == "stale"
        assert fb.get_branch(bid)["status"] == "stale"
        assert ship.ship_completion.completion_history(bid) == []

        events = ship.ship_completion.invalidation_history(bid)
        assert len(events) == 1
        assert events[0]["reason"] == "head-advanced"
        assert events[0]["tested_sha"] != events[0]["observed_sha"]
        assert events[0]["actor"] == "changeme"
        assert events[0]["identity_source"] == "pytest:test-session"
        with ship.ship_state.dbutil.connect() as conn:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(
                    "UPDATE fix_branch_ship_invalidation_event SET actor='forged' "
                    "WHERE id=?", (events[0]["id"],),
                )
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(
                    "DELETE FROM fix_branch_ship_invalidation_event WHERE id=?",
                    (events[0]["id"],),
                )

    def test_concurrent_sync_writes_one_completion_event(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid, wfid = _shipped(fb, catalog, repo, ship, stub_client)
        _finish_run(wfid, "done")
        results = []
        failures = []

        def sync():
            try:
                results.append(ship.sync_completion(bid))
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=sync) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert failures == []
        assert all(not thread.is_alive() for thread in threads)
        assert sorted(result["changed"] for result in results) == [False, True]
        assert len(ship.ship_completion.completion_history(bid)) == 1

class TestReShip:
    """A rolled-back branch may not ship again on the OLD approval: fresh validation + fresh approving review required."""

    def test_rolled_back_refuses_on_old_approval(self, fb, catalog, repo,
                                                 ship, stub_client):
        bid = _rolled_back(fb, catalog, repo, ship, stub_client)
        assert _refused(ship, bid, stub_client) == "rolled-back"

    def test_fresh_validation_alone_not_enough(self, fb, catalog, repo,
                                               ship, stub_client):
        """A new passing validation without a NEW approving review still refuses; status stays 'rolled-back'."""
        bid = _rolled_back(fb, catalog, repo, ship, stub_client)
        _validate_current(fb, bid)
        assert _refused(ship, bid, stub_client) in ("rolled-back", "not-approved")

    def test_fresh_validation_and_review_allow_reship(self, fb, catalog,
                                                      repo, ship,
                                                      stub_client):
        bid = _rolled_back(fb, catalog, repo, ship, stub_client)
        previous_workflow_id = fb.latest_ship(bid)["workflow_id"]
        _validate_current(fb, bid)
        fb.record_review(bid, reviewer="changeme", decision="approve",
                         rationale="re-validated after rollback")
        res = _ship(ship, bid, stub_client)
        assert fb.get_branch(bid)["status"] == "shipping"
        row = fb.latest_ship(bid)
        assert row["id"] == res["ship_id"]
        first = fb.get_branch(bid)["reviews"][0]
        assert row["workflow_id"] != previous_workflow_id
        assert row["approval_review_id"] > first["id"]
        waiting = ship.sync_completion(bid)
        assert "no workflow_run row" in waiting["error"]
        assert fb.get_branch(bid)["status"] == "shipping"
        assert len(ship.ship_completion.completion_history(bid)) == 1
        _finish_run(row["workflow_id"], "done")
        completed = ship.sync_completion(bid)
        assert completed["ship_id"] == row["id"]
        assert completed["workflow_status"] == "done"
        assert len(ship.ship_completion.completion_history(bid)) == 2


class TestRepoIdentity:
    def test_no_origin_fails_closed(self, ship, repo):
        _git(repo, "remote", "remove", "origin")
        with pytest.raises(ValueError, match="requires an origin"):
            ship.derive_repo_name(str(repo))

    def test_explicit_repo_name_cannot_override_origin(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid = _approved_branch(fb, catalog, repo)
        with pytest.raises(ValueError, match="does not match"):
            _ship(ship, bid, stub_client, repo_name="override/name")
        assert fb.latest_ship(bid) is None

    def test_exact_explicit_repo_name_is_only_an_assertion(
        self, fb, catalog, repo, ship, stub_client
    ):
        bid = _approved_branch(fb, catalog, repo)
        res = _ship(
            ship, bid, stub_client, repo_name="acme/catalyrst-e2e"
        )
        assert res["repo"] == "acme/catalyrst-e2e"
