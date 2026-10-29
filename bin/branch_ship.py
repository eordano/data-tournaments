#!/usr/bin/env python3
"""Fail-closed ship gateway: the ONLY path from a fix branch to the release workflow.
Repo and commit DERIVE from the branch record (never caller-supplied).

ship_branch raises ShipRefused (``.reason`` code) unless every gate holds: refresh_head()
first ('stale'); status exactly 'approved' ('failed' | 'stale' | 'rejected' |
'already-shipped' | 'not-approved'); latest approving review's tested_sha == head_sha
('approval-not-current'); a PASSED validation at the current head
('no-passing-validation'). On acceptance it shells out to
the immutable Nix-store ``data-tournaments-release-client`` closure; temporalio is never
imported here and there is no caller-controlled command override. The exact request and a
``launching`` event are committed with status ``shipping`` BEFORE that call. Retries
re-adopt the same deterministic Temporal workflow id; a completed launch is never run twice.

sync_completion projects the workflow_run outcome: 'done' -> 'shipped', 'rolled-back' ->
'rolled-back', 'running' -> no change, no row -> error dict. A rolled-back branch needs a
FRESH validation and approving review at the current head, newer than the last ship
record ('ship-in-progress' while in flight, 'rolled-back' until then).
refusal_matrix returns every gate with its pass/fail.

CLI: ship --id N --requested-by WHO [--project P --domain D] [--repo-name ORG/REPO];
sync --id N; check --id N.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import dbutil, fix_branches, gitutil, ship_completion, ship_state
from bin.cliutil import subcommands
from bin.operator_identity import (
    authoritative_actor as _authoritative_actor,
)
from bin.operator_identity import (
    identity_source as _identity_source,
)
from bin.release_workflow.models import (
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    DEFAULT_MONITOR_WINDOW_SECONDS,
    DEFAULT_RELEASE_TASK_QUEUE,
    RELEASE_LAUNCH_CONTRACT_VERSION,
    RELEASE_START_RESULT_PREFIX,
    RELEASE_START_RESULT_VERSION,
    validate_repo_key,
)

RELEASE_CLIENT_EXECUTABLE = "data-tournaments-release-client"



class ShipRefused(Exception):
    """``.reason``: 'stale' | 'failed' | 'rejected' | 'already-shipped' | 'not-approved' | 'ship-in-progress' | 'rolled-back' | 'approval-not-current' | 'no-passing-validation'."""

    def __init__(self, reason: str, detail: str):
        self.reason = reason
        self.detail = detail
        super().__init__(f"[{reason}] {detail}")

class ShipClientError(Exception):
    """Release client exited nonzero; the ship did NOT happen."""

def _latest_approval(branch: dict) -> dict | None:
    approvals = [r for r in branch["reviews"] if r["decision"] == "approve"]
    return approvals[-1] if approvals else None

_STATUS_REASON = {
    "stale": "stale",
    "failed": "failed",
    "rejected": "rejected",
    "shipped": "already-shipped",
    "shipping": "ship-in-progress",
    "rolled-back": "rolled-back",
}

def refusal_matrix(fix_branch_id: int) -> dict:
    """Refresh the head FIRST, then evaluate every ship gate with its current pass/fail."""
    branch = fix_branches.refresh_head(fix_branch_id)
    status = branch["status"]
    head_sha = branch["head_sha"]

    approval = _latest_approval(branch)
    cv = branch["current_validation"]
    last_ship = fix_branches.latest_ship(fix_branch_id)

    approval_fresh = approval is not None and (
        last_ship is None
        or (last_ship["approval_review_id"] is not None
            and approval["id"] > last_ship["approval_review_id"])
    )
    validation_fresh = cv is not None and (
        last_ship is None
        or (last_ship["validation_id"] is not None
            and cv["id"] > last_ship["validation_id"])
    )

    gates = {
        "head-current": status != "stale",
        "status-approved": status == "approved",
        "approval-current": (
            approval is not None and approval["tested_sha"] == head_sha
        ),
        "validation-passed": cv is not None and cv["passed"] == 1,
        "no-ship-in-progress": status != "shipping",
        "approval-fresh": approval_fresh and validation_fresh,
    }

    reason = _STATUS_REASON.get(status)
    if reason is None:
        if status != "approved":
            reason = "not-approved"
        elif not gates["approval-current"]:
            reason = "approval-not-current"
        elif not gates["validation-passed"]:
            reason = "no-passing-validation"
        elif not gates["approval-fresh"]:
            reason = "rolled-back"

    return {
        "fix_branch_id": fix_branch_id,
        "status": status,
        "head_sha": head_sha,
        "repo_path": branch["repo_path"],
        "branch_name": branch["branch_name"],
        "gates": gates,
        "ship_allowed": reason is None,
        "refusal_reason": reason,
        "approved_sha": approval["tested_sha"] if approval else None,
        "approval_review_id": approval["id"] if approval else None,
        "validation_id": cv["id"] if cv else None,
        "last_ship": last_ship,
    }

def _repo_name_from_origin_url(url: str) -> str | None:
    """Return normalized owner/repo from one supported Git-origin URL."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if (
        not raw
        or "\x00" in raw
        or len(raw) > 4096
        or any(character.isspace() for character in raw)
    ):
        return None

    if "://" in raw:
        try:
            parsed = urlsplit(raw)
            hostname = parsed.hostname
        except ValueError:
            return None
        if (
            parsed.scheme.lower() not in {"https", "ssh"}
            or not hostname
            or parsed.query
            or parsed.fragment
            or parsed.password is not None
        ):
            return None
        path = parsed.path
    else:
        if ":" not in raw:
            return None
        remote, path = raw.split(":", 1)
        if not remote or "/" in remote or "\\" in remote:
            return None

    if "%" in path or "\\" in path:
        return None
    parts = path.strip("/").split("/")
    if len(parts) != 2 or any(not part for part in parts):
        return None
    owner, repository = (part.lower() for part in parts)
    repository = repository.removesuffix(".git")
    if not repository:
        return None
    try:
        return validate_repo_key(f"{owner}/{repository}")
    except (TypeError, ValueError):
        return None

def derive_repo_name(repo_path: str) -> str:
    """Return the canonical owner/repository key bound to origin."""
    try:
        url = gitutil.git(repo_path, "remote", "get-url", "origin")
    except ValueError as exc:
        raise ValueError(
            "canonical repo_key requires an origin remote"
        ) from exc
    repo_key = _repo_name_from_origin_url(url)
    if repo_key is None:
        raise ValueError("origin remote does not contain a canonical repo_key")
    return validate_repo_key(repo_key)

_ALLOWED_EXTRA_ARGS = {"--approval-timeout", "--monitor-window"}


def _validated_extra_args(extra_args: list[str]) -> dict[str, float]:
    """Normalize bounded release tuning flags; reject control-plane overrides."""
    result = {
        "--approval-timeout": float(DEFAULT_APPROVAL_TIMEOUT_SECONDS),
        "--monitor-window": float(DEFAULT_MONITOR_WINDOW_SECONDS),
    }
    seen: set[str] = set()
    index = 0
    while index < len(extra_args):
        flag = extra_args[index]
        if flag not in _ALLOWED_EXTRA_ARGS or flag in seen:
            raise ValueError(
                "extra_args may contain each of --approval-timeout and "
                "--monitor-window at most once"
            )
        if index + 1 >= len(extra_args):
            raise ValueError(f"{flag} requires a value")
        value = extra_args[index + 1]
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{flag} must be a positive number") from None
        if not 0 < seconds <= 31_536_000:
            raise ValueError(f"{flag} must be between 0 and 31536000 seconds")
        result[flag] = seconds
        seen.add(flag)
        index += 2
    return result


def _client_artifacts(argv: list[str]) -> list[Path]:
    """Return executable/source artifacts whose bytes define this client."""
    artifacts = [Path(argv[0])]
    for token in argv[1:]:
        candidate = Path(token)
        if not candidate.is_absolute():
            candidate = _REPO_ROOT / candidate
        if candidate.is_file():
            artifacts.append(candidate.resolve())
    if "-m" in argv:
        module_index = argv.index("-m") + 1
        if module_index >= len(argv):
            raise ValueError("release client -m requires a module")
        module_path = Path(*argv[module_index].split("."))
        candidates = (
            _REPO_ROOT / module_path.with_suffix(".py"),
            _REPO_ROOT / module_path / "__main__.py",
        )
        source = next((path for path in candidates if path.is_file()), None)
        if source is None:
            raise ValueError(
                f"release client module {argv[module_index]!r} is not local"
            )
        artifacts.append(source.resolve())
        artifacts.extend(sorted(source.parent.glob("*.py")))
    return list(dict.fromkeys(artifacts))


def _client_artifact_digest(argv: list[str]) -> str:
    """Hash normalized argv plus every executable/source artifact it names."""
    if not argv or not all(isinstance(value, str) for value in argv):
        raise ValueError("release client argv must be a non-empty string list")
    digest = hashlib.sha256()
    digest.update(json.dumps(argv, separators=(",", ":")).encode())
    for artifact in _client_artifacts(argv):
        if not artifact.is_file():
            raise ValueError(f"release client artifact is missing: {artifact}")
        digest.update(b"\0artifact\0")
        digest.update(str(artifact).encode())
        digest.update(b"\0")
        with artifact.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _release_client_command() -> str:
    """Resolve the one production client from its immutable Nix closure."""
    executable = shutil.which(RELEASE_CLIENT_EXECUTABLE)
    if executable is None:
        raise ValueError(
            f"release client executable is unavailable: {RELEASE_CLIENT_EXECUTABLE}"
        )
    resolved = Path(executable).resolve(strict=True)
    try:
        resolved.relative_to("/nix/store")
    except ValueError:
        raise ValueError(
            "release client executable must resolve inside /nix/store"
        ) from None
    return shlex.quote(str(resolved))


def _normalized_client_contract(command: str) -> tuple[list[str], str]:
    """Resolve a client command and bind the exact executable/source bytes."""
    argv = shlex.split(command)
    if not argv:
        raise ValueError("release client command must be non-empty")
    executable = shutil.which(argv[0])
    if executable is None:
        raise ValueError(f"release client executable is unavailable: {argv[0]}")
    argv[0] = str(Path(executable).resolve(strict=True))
    return argv, _client_artifact_digest(argv)


def _parse_start_result(output: str, *, expected_workflow_id: str) -> dict:
    """Parse the trusted client's sole versioned start-result record."""
    records = [
        line[len(RELEASE_START_RESULT_PREFIX) :]
        for line in output.splitlines()
        if line.startswith(RELEASE_START_RESULT_PREFIX)
    ]
    if len(records) != 1:
        raise ValueError("release client must emit exactly one start-result record")
    try:
        result = json.loads(records[0])
    except json.JSONDecodeError as exc:
        raise ValueError("release client start-result is not valid JSON") from exc
    if not isinstance(result, dict) or set(result) != {
        "version",
        "outcome",
        "workflow_id",
        "temporal_run_id",
    }:
        raise ValueError("release client start-result has an invalid shape")
    if type(result["version"]) is not int or result["version"] != RELEASE_START_RESULT_VERSION:
        raise ValueError("release client start-result version is unsupported")
    if result["outcome"] not in ("started", "already-started"):
        raise ValueError("release client start-result outcome is invalid")
    if result["workflow_id"] != expected_workflow_id:
        raise ValueError(
            f"release client returned workflow {result['workflow_id']!r}, "
            f"expected {expected_workflow_id!r}"
        )
    temporal_run_id = result["temporal_run_id"]
    if (
        not isinstance(temporal_run_id, str)
        or temporal_run_id != temporal_run_id.strip()
        or not temporal_run_id
        or len(temporal_run_id) > 1024
        or "\x00" in temporal_run_id
    ):
        raise ValueError("release client returned an invalid Temporal run id")
    return result


def ship_branch(
    fix_branch_id: int,
    *,
    requested_by: str | None,
    project: str = "",
    domain: str = "",
    repo_name: str | None = None,
    extra_args: list[str] | None = None,
) -> dict:
    """Durably claim, then idempotently start one exact release workflow."""
    tuning = _validated_extra_args(list(extra_args or []))
    requested_by = _authoritative_actor(requested_by, action="branch ship")
    identity_source = _identity_source()
    task_queue = os.environ.get("RELEASE_TASK_QUEUE", DEFAULT_RELEASE_TASK_QUEUE)
    with ship_state.launch_lock(fix_branch_id):
        branch = fix_branches.refresh_head(fix_branch_id)
        client_argv = None
        client_artifact_digest = None
        if branch["status"] == "approved":
            client_argv, client_artifact_digest = _normalized_client_contract(
                _release_client_command()
            )
        derived_repo_key = derive_repo_name(branch["repo_path"])
        if repo_name is not None and validate_repo_key(repo_name) != derived_repo_key:
            raise ValueError(
                "repo_name does not match the branch repository origin"
            )
        repo = derived_repo_key
        try:
            claim = ship_state.claim_launch(
                fix_branch_id,
                requested_by=requested_by,
                identity_source=identity_source,
                repo=repo,
                project=project,
                domain=domain,
                approval_timeout_seconds=tuning["--approval-timeout"],
                monitor_window_seconds=tuning["--monitor-window"],
                task_queue=task_queue,
                client_contract_version=RELEASE_LAUNCH_CONTRACT_VERSION,
                client_argv=client_argv,
                client_artifact_digest=client_artifact_digest,
            )
        except ship_state.ShipStateRefused as exc:
            raise ShipRefused(exc.reason, exc.detail) from None

        request = claim["request"]
        repo = request["repo"]
        head_sha = claim["head_sha"]
        workflow_id = claim["workflow_id"]
        if not claim["should_launch"]:
            return {
                "workflow_id": workflow_id,
                "head_sha": head_sha,
                "repo": repo,
                "ship_id": claim["ship_id"],
                "attempt_no": claim["attempt_no"],
                "recovered": True,
                "temporal_run_id": claim["temporal_run_id"],
                "argv": [],
                "output": f"already launched {workflow_id}",
            }

        persisted_client_argv = request["client_argv"]
        try:
            current_digest = _client_artifact_digest(persisted_client_argv)
        except (OSError, ValueError) as exc:
            detail = f"persisted release client contract is unavailable: {exc}"
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail) from None
        if current_digest != request["client_artifact_digest"]:
            detail = "persisted release client artifacts changed after durable claim"
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail)

        argv = persisted_client_argv + [
            "start",
            repo,
            head_sha,
            "--project", request["project"],
            "--domain", request["domain"],
            "--requested-by", request["requested_by"],
            "--idempotent",
            "--launch-generation", request["launch_generation"],
            "--approval-timeout", str(request["approval_timeout_seconds"]),
            "--monitor-window", str(request["monitor_window_seconds"]),
            "--task-queue", request["task_queue"],
        ]

        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                cwd=str(_REPO_ROOT),
                check=False,
                timeout=120,
            )
        except subprocess.TimeoutExpired as exc:
            detail = f"release client timed out after 120s: {exc}"
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail) from None
        except OSError as exc:
            detail = f"release client failed to start: {exc}"
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail) from None

        output = proc.stdout + (("\n" + proc.stderr) if proc.stderr else "")
        if proc.returncode != 0:
            detail = (
                f"release client exited {proc.returncode} for fix_branch "
                f"{fix_branch_id} ({repo}@{head_sha[:12]}): {output.strip()}"
            )
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail)

        try:
            start_result = _parse_start_result(
                output, expected_workflow_id=workflow_id
            )
        except ValueError as exc:
            detail = f"release client returned no valid execution identity: {exc}"
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail)

        if start_result["outcome"] == "already-started" and not claim["recovered"]:
            detail = (
                "initial release launch collided with an existing Temporal workflow"
            )
            ship_state.finish_launch(claim, state="failed", detail=detail)
            raise ShipClientError(detail)

        ship_state.finish_launch(
            claim,
            state="launched",
            detail=output.strip(),
            workflow_id=start_result["workflow_id"],
            temporal_run_id=start_result["temporal_run_id"],
        )
        return {
            "workflow_id": workflow_id,
            "temporal_run_id": start_result["temporal_run_id"],
            "head_sha": head_sha,
            "repo": repo,
            "ship_id": claim["ship_id"],
            "attempt_no": claim["attempt_no"],
            "recovered": claim["recovered"],
            "argv": argv,
            "output": output,
        }

def sync_completion(
    fix_branch_id: int, *, actor: str | None = None
) -> dict:
    """Atomically project the latest exact launched Temporal run and provenance."""
    principal = _authoritative_actor(actor, action="branch ship completion")
    source = _identity_source()
    with ship_state.launch_lock(fix_branch_id):
        branch = fix_branches.get_branch(fix_branch_id)
        try:
            return ship_completion.project_completion(
                fix_branch_id,
                expected_head=branch["head_sha"],
                actor=principal,
                identity_source=source,
            )
        except ship_completion.CompletionRefused as exc:
            raise ShipRefused(exc.reason, exc.detail) from None

def main(argv: list[str] | None = None) -> int:
    ident = ("--id", {"type": int, "required": True})
    args = subcommands("Fail-closed ship gateway for approved fix branches.", [
        ("ship", [ident, "--requested-by", ("--project", {"default": ""}), ("--domain", {"default": ""}),
                  ("--repo-name", {"default": None,
                                   "help": "canonical repo identity assertion; it must equal the "
                                           "clone's origin owner/repository key)"})],
         "ship an approved branch (fail-closed)"),
        ("sync", [ident], "project the release workflow outcome onto the branch"),
        ("check", [ident], "print the refusal matrix JSON"),
    ], prog="branch_ship.py").parse_args(argv)
    if args.cmd == "check":
        dbutil.print_json(refusal_matrix(args.id))
        return 0
    if args.cmd == "sync":
        res = sync_completion(args.id)
        dbutil.print_json(res)
        return 1 if "error" in res else 0
    try:
        dbutil.print_json(
            ship_branch(
                args.id,
                requested_by=args.requested_by,
                project=args.project,
                domain=args.domain,
                repo_name=args.repo_name,
            )
        )
        return 0
    except ShipRefused as exc:
        dbutil.print_json({"refused": exc.reason, "detail": exc.detail})
        return 1
    except ShipClientError as exc:
        dbutil.print_json({"error": str(exc)})
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
