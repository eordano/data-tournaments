#!/usr/bin/env python3
"""Ordered-check validation for improvements without a RED leg: reuses
``branch_validator`` pure parsing helpers, records RED as NULL and the check count in
the GREEN fields."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import tempfile
from pathlib import Path

from bin import branch_validator as bv
from bin import fix_branches

ENVIRONMENT_SCHEMA_VERSION = 6
_PRIVATE_ROOT_TOKEN = "{validation-private}"
_MAX_TRACKED_INPUTS = 50_000
_MAX_TRACKED_PATH_BYTES = 8 * 1024 * 1024
_MAX_TRACKED_FILE_BYTES = 1024 * 1024 * 1024
_MAX_TRACKED_TREE_BYTES = 8 * 1024 * 1024 * 1024
_FIXED_PROCESS_ENVIRONMENT = {
    "HOME": f"{_PRIVATE_ROOT_TOKEN}/home",
    "TMPDIR": f"{_PRIVATE_ROOT_TOKEN}/tmp",
    "TMP": f"{_PRIVATE_ROOT_TOKEN}/tmp",
    "TEMP": f"{_PRIVATE_ROOT_TOKEN}/tmp",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
_RESERVED_PROCESS_ENVIRONMENT = frozenset(_FIXED_PROCESS_ENVIRONMENT) | {"PATH"}
_ENVIRONMENT_KEYS = {
    "schema_version",
    "runtime_inputs",
    "shell_program",
    "runtime_source",
    "prepare_program",
    "source_repo",
    "source_revision",
    "execution_environment",
    "process_environment",
    "validator_program",
    "isolation",
    "check_timeout_s",
}
_STORE_PATH_RE = re.compile(
    r"/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[^/\x00]+(?:/[^\x00]+)*"
)
_SOURCE_REVISION_RE = re.compile(r"[0-9a-f]{40}")


def _store_path(value, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or not _STORE_PATH_RE.fullmatch(value)
        or any(part in (".", "..") for part in value.split("/"))
    ):
        raise ValueError(
            f"validation environment {field} must be an immutable /nix/store path"
        )
    return value


def _process_environment_policy(
    runtime_inputs: list[str], execution_environment: dict[str, str]
) -> dict[str, str]:
    reserved = sorted(set(execution_environment) & _RESERVED_PROCESS_ENVIRONMENT)
    if reserved:
        raise ValueError(
            "validation execution_environment cannot override fixed process keys: "
            f"{reserved}"
        )
    return {
        **execution_environment,
        **_FIXED_PROCESS_ENVIRONMENT,
        "PATH": ":".join(f"{store_path}/bin" for store_path in runtime_inputs),
    }


def normalize_environment(environment: dict) -> dict:
    """Validate and canonicalise the secret-free Nix validation descriptor."""
    if not isinstance(environment, dict):
        raise ValueError("validation environment must be a JSON object")
    unknown = sorted(set(environment) - _ENVIRONMENT_KEYS)
    if unknown:
        raise ValueError(f"validation environment has unknown fields: {unknown}")
    if environment.get("schema_version") != ENVIRONMENT_SCHEMA_VERSION:
        raise ValueError(
            f"validation environment schema_version must be "
            f"{ENVIRONMENT_SCHEMA_VERSION}"
        )
    runtime_inputs = environment.get("runtime_inputs")
    if not isinstance(runtime_inputs, list) or not runtime_inputs:
        raise ValueError(
            "validation environment runtime_inputs must be a non-empty list"
        )
    runtime_inputs = [
        _store_path(value, field=f"runtime_inputs[{index}]")
        for index, value in enumerate(runtime_inputs)
    ]
    if len(set(runtime_inputs)) != len(runtime_inputs):
        raise ValueError("validation environment runtime_inputs contains duplicates")
    shell_program = _store_path(environment.get("shell_program"), field="shell_program")
    runtime_source = _store_path(
        environment.get("runtime_source"), field="runtime_source"
    )
    prepare_program = _store_path(
        environment.get("prepare_program"), field="prepare_program"
    )
    source_repo = _store_path(environment.get("source_repo"), field="source_repo")
    source_revision = environment.get("source_revision")
    if not isinstance(source_revision, str) or not _SOURCE_REVISION_RE.fullmatch(
        source_revision
    ):
        raise ValueError(
            "validation environment source_revision must be exactly 40 "
            "lowercase hexadecimal characters"
        )
    execution_environment = environment.get("execution_environment")
    if not isinstance(execution_environment, dict) or not execution_environment:
        raise ValueError(
            "validation environment execution_environment must be a non-empty object"
        )
    if any(
        not isinstance(key, str)
        or not key
        or "=" in key
        or "\x00" in key
        or not isinstance(value, str)
        or "\x00" in value
        for key, value in execution_environment.items()
    ):
        raise ValueError(
            "validation environment execution_environment keys and values "
            "must be NUL-free strings and keys cannot contain '='"
        )
    execution_environment = dict(execution_environment)
    process_environment = _process_environment_policy(
        runtime_inputs, execution_environment
    )
    supplied_process_environment = environment.get("process_environment")
    if (
        supplied_process_environment is not None
        and supplied_process_environment != process_environment
    ):
        raise ValueError(
            "validation environment process_environment disagrees with derived policy"
        )
    validator_program = _store_path(
        environment.get("validator_program"), field="validator_program"
    )
    check_timeout_s = environment.get("check_timeout_s")
    if (
        not isinstance(check_timeout_s, int)
        or isinstance(check_timeout_s, bool)
        or not 1 <= check_timeout_s <= 7200
    ):
        raise ValueError(
            "validation environment check_timeout_s must be between 1 and 7200"
        )
    isolation = environment.get("isolation")
    if not isinstance(isolation, dict) or set(isolation) != {
        "backend",
        "concurrency",
        "cpu_model",
        "gate_views",
        "immutable_runtime_paths",
        "input_policy",
        "memory_mib",
        "regenerable_tracked_paths",
        "untracked_output_paths",
        "network",
        "read_only_mounts",
        "trusted_harness_paths",
        "vcpu",
        "writable_mounts",
    }:
        raise ValueError("validation environment isolation fields are incomplete")
    gate_views = isolation["gate_views"]
    harness_paths = isolation["trusted_harness_paths"]
    immutable_paths = isolation["immutable_runtime_paths"]
    regenerable_paths = isolation["regenerable_tracked_paths"]
    untracked_paths = isolation["untracked_output_paths"]
    if (
        isolation["backend"] != "fresh-microvm-per-gate-v4"
        or isolation["cpu_model"] != "max"
        or isolation["network"] != "disabled"
        or isolation["read_only_mounts"] != ["nix-store", "trusted-harness", "worktree"]
        or isolation["writable_mounts"] != ["guest-overlay"]
        or not isinstance(gate_views, list)
        or not gate_views
        or any(view not in ("candidate-head", "trusted-base") for view in gate_views)
        or not isinstance(harness_paths, list)
        or isolation["concurrency"] != 1
        or isolation["input_policy"] != "dual-view-tested-head-overlay-ro-v4"
        or not isinstance(immutable_paths, list)
        or not immutable_paths
        or not isinstance(regenerable_paths, list)
        or not isinstance(untracked_paths, list)
        or not isinstance(isolation["memory_mib"], int)
        or isinstance(isolation["memory_mib"], bool)
        or not 512 <= isolation["memory_mib"] <= 65_536
        or not isinstance(isolation["vcpu"], int)
        or isinstance(isolation["vcpu"], bool)
        or not 1 <= isolation["vcpu"] <= 16
    ):
        raise ValueError(
            "validation environment isolation must use one serial offline microVM "
            "per gate, a read-only worktree and a guest-only overlay"
        )
    all_path_lists = (
        [immutable_paths, harness_paths] + regenerable_paths + untracked_paths
    )
    if any(
        not isinstance(paths, list)
        or len(set(paths)) != len(paths)
        or any(
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\x00" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            for path in paths
        )
        for paths in all_path_lists
    ):
        raise ValueError(
            "validation isolation paths must be unique safe relative paths"
        )
    forbidden = (".git", "node_modules")
    if any(
        path in ("test", "tests") or path == item or path.startswith(item + "/")
        for paths in regenerable_paths + untracked_paths
        for path in paths
        for item in forbidden
    ):
        raise ValueError(
            "validation output policies cannot include git, whole test trees or root tools"
        )
    if any(
        path.split("/", 1)[0] in ("test", "tests")
        and not any(path.startswith(root + "/") for root in harness_paths)
        for paths in regenerable_paths + untracked_paths
        for path in paths
    ):
        raise ValueError("test outputs require a protected harness root")
    return {
        "schema_version": ENVIRONMENT_SCHEMA_VERSION,
        "runtime_inputs": runtime_inputs,
        "shell_program": shell_program,
        "runtime_source": runtime_source,
        "prepare_program": prepare_program,
        "source_repo": source_repo,
        "source_revision": source_revision,
        "execution_environment": execution_environment,
        "process_environment": process_environment,
        "validator_program": validator_program,
        "isolation": dict(isolation),
        "check_timeout_s": check_timeout_s,
    }


def environment_fingerprint(
    commands: list[str], environment: dict
) -> tuple[str, str, dict]:
    """Return sha256, canonical payload JSON, and canonical environment."""
    if isinstance(environment, dict) and environment.get('kind') == 'unity-native-v1':
        from bin import unity_validation
        return unity_validation.fingerprint(commands, environment)
    normalized = normalize_environment(environment)
    if len(normalized["isolation"]["gate_views"]) != len(commands):
        raise ValueError(
            "validation gate_views must contain exactly one view per command"
        )
    if len(normalized["isolation"]["untracked_output_paths"]) != len(commands):
        raise ValueError(
            "validation untracked_output_paths must contain one policy per command"
        )
    if len(normalized["isolation"]["regenerable_tracked_paths"]) != len(commands):
        raise ValueError(
            "validation regenerable_tracked_paths must contain one policy per command"
        )
    payload = {
        "schema_version": ENVIRONMENT_SCHEMA_VERSION,
        "commands": commands,
        "environment": normalized,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded, normalized


def _assert_runtime_source(normalized_environment: dict) -> None:
    """Bind claimed provenance to the store tree executing this driver."""
    expected = Path(normalized_environment["runtime_source"])
    actual = Path(__file__).resolve().parents[1]
    try:
        matches = expected.samefile(actual)
    except OSError:
        matches = False
    if not matches:
        raise RuntimeError(
            f"validation runtime source mismatch: expected {expected}, executing {actual}"
        )


FAILURE_EXIT_BASE = 20
TIMEOUT_EXIT_BASE = 40


def _file_sha256(path: Path, *, byte_budget: list[int] | None = None) -> str:
    size = path.lstat().st_size
    if size > _MAX_TRACKED_FILE_BYTES:
        raise RuntimeError(f"validation input exceeds file byte limit: {path}")
    if byte_budget is not None:
        byte_budget[0] += size
        if byte_budget[0] > _MAX_TRACKED_TREE_BYTES:
            raise RuntimeError("validation inputs exceed aggregate byte limit")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _tracked_inputs(worktree: Path) -> list[dict[str, object]]:
    """NUL-delimited manifest of exact tested-HEAD files, including symlinks."""
    with tempfile.TemporaryFile() as path_stream:
        process = subprocess.run(
            ["git", "-C", str(worktree), "ls-files", "-z", "--cached"],
            stdout=path_stream,
            stderr=subprocess.PIPE,
            env=bv.gitutil.git_env(),
            timeout=60,
            check=False,
        )
        path_bytes = path_stream.tell()
        if path_bytes > _MAX_TRACKED_PATH_BYTES:
            raise RuntimeError("validation tracked path list exceeds 8 MiB")
        path_stream.seek(0)
        raw_paths = path_stream.read()
    if process.returncode != 0:
        raise RuntimeError(
            "cannot enumerate validation inputs: "
            + process.stderr[-16_384:].decode(errors="replace").strip()
        )
    path_items = [item for item in raw_paths.split(b"\0") if item]
    if len(path_items) > _MAX_TRACKED_INPUTS:
        raise RuntimeError("validation tracked input count exceeds 50000")
    inputs = []
    byte_budget = [0]
    for raw_path in path_items:
        relative = os.fsdecode(raw_path)
        if (
            relative.startswith("/")
            or "\x00" in relative
            or any(part in ("", ".", "..") for part in relative.split("/"))
        ):
            raise RuntimeError(f"unsafe tracked validation path {relative!r}")
        path = worktree / relative
        if path.is_symlink():
            kind = "symlink"
            content = os.fsencode(os.readlink(path))
            digest = hashlib.sha256(content).hexdigest()
        elif path.is_file():
            kind = "file"
            digest = _file_sha256(path, byte_budget=byte_budget)
        else:
            raise RuntimeError(
                f"tracked validation input {relative!r} is not a file or symlink"
            )
        inputs.append(
            {
                "path": relative,
                "kind": kind,
                "mode": path.lstat().st_mode & 0o777,
                "sha256": digest,
            }
        )
    return sorted(inputs, key=lambda item: os.fsencode(item["path"]))


def _tree_digest(root: Path, relative_paths: list[str]) -> str:
    records = []
    byte_budget = [0]
    entry_count = 0
    path_bytes = 0

    def descendants(start: Path):
        nonlocal entry_count, path_bytes
        stack = [start]
        while stack:
            directory = stack.pop()
            try:
                iterator = os.scandir(directory)
            except OSError as exc:
                raise RuntimeError(
                    f"cannot inspect trusted harness: {directory}"
                ) from exc
            with iterator:
                for entry in iterator:
                    path = Path(entry.path)
                    item_path = path.relative_to(root).as_posix()
                    entry_count += 1
                    path_bytes += len(os.fsencode(item_path))
                    if (
                        entry_count > _MAX_TRACKED_INPUTS
                        or path_bytes > _MAX_TRACKED_PATH_BYTES
                    ):
                        raise RuntimeError("trusted harness exceeds entry/path budget")
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(path)
                    yield path, info

    for relative in relative_paths:
        start = root / relative
        if not start.exists() or start.is_symlink():
            if not start.is_symlink():
                raise RuntimeError(f"trusted harness path is absent: {relative}")
        entry_count += 1
        path_bytes += len(os.fsencode(relative))
        if entry_count > _MAX_TRACKED_INPUTS or path_bytes > _MAX_TRACKED_PATH_BYTES:
            raise RuntimeError("trusted harness exceeds entry/path budget")
        paths = [(start, start.lstat())]
        if start.is_dir() and not start.is_symlink():
            paths.extend(descendants(start))
        for path, stat_result in paths:
            item_path = path.relative_to(root).as_posix()
            mode = stat_result.st_mode & 0o777
            if path.is_symlink():
                kind = "symlink"
                body = os.fsencode(os.readlink(path))
                digest = hashlib.sha256(body).hexdigest()
            elif path.is_file():
                kind = "file"
                digest = _file_sha256(path, byte_budget=byte_budget)
            elif path.is_dir():
                kind = "directory"
                digest = hashlib.sha256(b"").hexdigest()
            else:
                raise RuntimeError(
                    f"trusted harness has unsupported object: {item_path}"
                )
            records.append(
                {
                    "path": item_path,
                    "kind": kind,
                    "mode": mode,
                    "sha256": digest,
                }
            )
    records.sort(key=lambda item: os.fsencode(item["path"]))
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _contract_b64(
    command: str,
    ordinal: int,
    total: int,
    normalized_environment: dict,
    manifest_sha256: str,
    manifest_entries: int,
    immutable_runtime_paths: list[str],
    untracked_output_paths: list[str],
    regenerable_tracked_paths: list[str],
    gate_view: str,
    trusted_harness_root: str,
    trusted_harness_paths: list[str],
    trusted_harness_sha256: str,
) -> str:
    contract = {
        "schema_version": 4,
        "command": command,
        "ordinal": ordinal,
        "total": total,
        "tracked_manifest_sha256": manifest_sha256,
        "tracked_manifest_entries": manifest_entries,
        "immutable_runtime_paths": immutable_runtime_paths,
        "untracked_output_paths": untracked_output_paths,
        "regenerable_tracked_paths": regenerable_tracked_paths,
        "gate_view": gate_view,
        "trusted_harness_root": trusted_harness_root,
        "trusted_harness_paths": trusted_harness_paths,
        "trusted_harness_sha256": trusted_harness_sha256,
        "process_environment": normalized_environment["process_environment"],
        "shell_program": normalized_environment["shell_program"],
        "timeout_s": normalized_environment["check_timeout_s"],
    }
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(encoded).decode("ascii")


def _launcher_environment(
    normalized_environment: dict, private_root: str
) -> dict[str, str]:
    """Minimal host environment for the trusted launcher, never candidate code."""
    home = Path(private_root) / "home"
    tmp = Path(private_root) / "tmp"
    home.mkdir(mode=0o700, parents=True)
    tmp.mkdir(mode=0o700, parents=True)
    return {
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "TMP": str(tmp),
        "TEMP": str(tmp),
        "PATH": normalized_environment["process_environment"]["PATH"],
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TERM": "dumb",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }


def _prepare_validation_worktree(
    worktree: Path, normalized_environment: dict, private_root: str
) -> tuple[list[dict[str, object]], str]:
    """Run only the immutable preparation program and prove tracked inputs stayed exact."""
    before = _tracked_inputs(worktree)
    process = subprocess.run(
        [normalized_environment["prepare_program"]],
        cwd=str(worktree),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=_launcher_environment(normalized_environment, private_root),
        timeout=normalized_environment["check_timeout_s"],
        check=False,
    )
    if process.returncode != 0:
        raise RuntimeError(
            f"immutable validation preparation failed with exit {process.returncode}: "
            + process.stdout[-16_384:]
        )
    after = _tracked_inputs(worktree)
    if after != before:
        raise RuntimeError("immutable validation preparation changed tracked inputs")
    for relative in normalized_environment["isolation"]["immutable_runtime_paths"]:
        path = worktree / relative
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError(
                f"immutable validation preparation did not create safe {relative}"
            )
    return after, process.stdout[-16_384:]


def _run_validation_vms(
    worktree: Path,
    commands: list[str],
    normalized_environment: dict,
    tracked_inputs: list[dict[str, object]],
    private_root: str,
    trusted_harness_root: Path,
    trusted_harness_sha256: str,
) -> tuple[int, str]:
    """Boot one fresh offline validator VM per gate; never execute candidate code here."""
    manifest = json.dumps(tracked_inputs, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    manifest_path = Path(private_root) / "tracked-inputs-v1.json"
    manifest_path.write_bytes(manifest)
    manifest_path.chmod(0o600)
    manifest_sha256 = hashlib.sha256(manifest).hexdigest()
    outputs = []
    total = len(commands)
    immutable = normalized_environment["isolation"]["immutable_runtime_paths"]
    policy = normalized_environment["isolation"]
    untracked_by_gate = policy["untracked_output_paths"]
    regenerable_by_gate = policy["regenerable_tracked_paths"]
    gate_views = policy["gate_views"]
    for ordinal, (command, untracked, regenerable, gate_view) in enumerate(
        zip(commands, untracked_by_gate, regenerable_by_gate, gate_views, strict=True),
        start=1,
    ):
        gate_root = Path(private_root) / f"gate-{ordinal}"
        gate_root.mkdir(mode=0o700)
        argv = [
            normalized_environment["validator_program"],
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
            f"ro:{trusted_harness_root}",
            "--contract-b64",
            _contract_b64(
                command,
                ordinal,
                total,
                normalized_environment,
                manifest_sha256,
                len(tracked_inputs),
                immutable,
                untracked,
                regenerable,
                gate_view,
                str(trusted_harness_root),
                policy["trusted_harness_paths"],
                trusted_harness_sha256,
            ),
            "--trusted-control-file",
            str(manifest_path),
        ]
        hard_timeout = normalized_environment["check_timeout_s"] + 300
        process = subprocess.Popen(
            argv,
            cwd=str(worktree),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=_launcher_environment(normalized_environment, str(gate_root)),
            start_new_session=True,
        )
        try:
            output, _ = process.communicate(timeout=hard_timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            final_output, _ = process.communicate()
            # communicate() retains output collected before TimeoutExpired.
            # Keep a bounded tail so setup/shutdown failures remain diagnosable.
            excerpt = (final_output or "")[-12_288:]
            raise RuntimeError(
                f"validation microVM gate {ordinal} exceeded hard timeout "
                f"of {hard_timeout}s"
                + (f":\n{excerpt}" if excerpt else "")
            ) from exc
        outputs.append(output)
        returncode = process.returncode
        if returncode == 0:
            continue
        if returncode not in (FAILURE_EXIT_BASE + ordinal, TIMEOUT_EXIT_BASE + ordinal):
            lines = output.splitlines()
            diagnostic = "\n".join(
                line
                for line in lines
                if any(
                    marker in line
                    for marker in (
                        "VALIDATION-",
                        "validation guest",
                        "Traceback",
                        "agent-run.service",
                    )
                )
            )[-4_096:]
            tail = "\n".join(lines[-80:])[-12_288:]
            excerpt = "\n".join(item for item in (diagnostic, tail) if item)
            raise RuntimeError(
                f"validation microVM gate {ordinal} failed closed with "
                f"infrastructure exit {returncode}"
                + (f":\n{excerpt}" if excerpt else "")
            )
        return returncode, "".join(outputs)
    return 0, "".join(outputs)


def _checks_from_guest_exit(
    commands: list[str], returncode: int, gate_views: list[str]
) -> tuple[list[dict], int, bool]:
    total = len(commands)
    if returncode == 0:
        return (
            [
                {
                    "ordinal": ordinal,
                    "command": command,
                    "view": view,
                    "status": "passed",
                    "exit_code": 0,
                }
                for ordinal, (command, view) in enumerate(
                    zip(commands, gate_views, strict=True), start=1
                )
            ],
            total,
            True,
        )
    if FAILURE_EXIT_BASE < returncode <= FAILURE_EXIT_BASE + total:
        failed_ordinal = returncode - FAILURE_EXIT_BASE
        failed_status = "failed"
    elif TIMEOUT_EXIT_BASE < returncode <= TIMEOUT_EXIT_BASE + total:
        failed_ordinal = returncode - TIMEOUT_EXIT_BASE
        failed_status = "timed-out"
    else:
        raise RuntimeError(
            f"validation microVM failed closed with infrastructure exit {returncode}"
        )
    checks = []
    for ordinal, (command, view) in enumerate(
        zip(commands, gate_views, strict=True), start=1
    ):
        if ordinal < failed_ordinal:
            check = {
                "ordinal": ordinal,
                "command": command,
                "view": view,
                "status": "passed",
                "exit_code": 0,
            }
        elif ordinal == failed_ordinal:
            check = {
                "ordinal": ordinal,
                "command": command,
                "view": view,
                "status": failed_status,
            }
        else:
            check = {
                "ordinal": ordinal,
                "command": command,
                "view": view,
                "status": "skipped",
            }
        checks.append(check)
    return checks, failed_ordinal - 1, False


def validate(
    fix_branch_id: int,
    *,
    commands: list[str],
    environment: dict,
    scratch_dir: str | None = None,
    protected_paths: list[str] | None = None,
    timeout_s: int = 1200,
    standing=None,
    before_record_locked=None,
) -> dict:
    """Validate one current branch with 1–16 ordered deterministic checks."""
    if isinstance(environment, dict) and environment.get('kind') == 'unity-native-v1':
        from bin import unity_validation
        return unity_validation.validate(fix_branch_id, commands=commands, environment=environment, standing=standing, before_record_locked=before_record_locked)
    if not commands or len(commands) > 16:
        raise ValueError("commands must contain between 1 and 16 deterministic checks")
    commands = [str(command).strip() for command in commands]
    if any(not command for command in commands):
        raise ValueError("deterministic check commands must be non-empty")
    if timeout_s < 1 or timeout_s > 7200:
        raise ValueError("timeout_s must be between 1 and 7200 seconds per check")

    branch = fix_branches.get_branch(fix_branch_id)
    repo_path = branch["repo_path"]
    head_sha = branch["head_sha"]
    base_sha = branch["base_sha"]
    edge = bv._check_return_edge(branch, standing) if standing is not None else None
    if edge is not None:
        bv._ensure_ranking_schema()
    encoded = json.dumps(commands, separators=(",", ":"))
    total = len(commands)
    environment_digest, environment_json, normalized_environment = (
        environment_fingerprint(commands, environment)
    )
    if timeout_s != normalized_environment["check_timeout_s"]:
        raise ValueError("timeout_s disagrees with the pinned validation environment")
    _assert_runtime_source(normalized_environment)
    provenance = {
        "environment_digest": environment_digest,
        "environment": normalized_environment,
    }

    reused_projection = []

    def project_reused_edge(conn, validation):
        if edge is not None:
            outcome = bv._reused_validation_outcome_in(conn, validation)
            evidence_id = bv._record_ranking_evidence_in(
                conn,
                fix_branch_id,
                validation_id=int(validation["id"]),
                tested_sha=validation["tested_sha"],
                outcome=outcome,
                standing=edge.standing,
                workorder_ref=edge.workorder_ref,
            )
            reused_projection.append((evidence_id, outcome))

    try:
        reused = fix_branches.reuse_validation(
            fix_branch_id,
            green_cmd=encoded,
            environment_digest=environment_digest,
            before_reuse_locked=before_record_locked,
            after_reuse_locked=project_reused_edge if edge is not None else None,
        )
    except bv.RankingEvidenceNeedsFreshValidation:
        reused = None
    if reused is not None:
        passed = bool(reused["passed"])
        outcome = (
            reused_projection[0][1]
            if reused_projection
            else ("passed" if passed else "failed")
        )
        return bv._result(
            fix_branch_id,
            edge,
            int(reused["id"]),
            reused["tested_sha"],
            outcome,
            ranking_evidence_id=(
                reused_projection[0][0] if reused_projection else None
            ),
            protected=[],
            protected_source={},
            log_digest=reused["log_digest"],
            harness_digest=None,
            mode="checks",
            checks=[],
            red=None,
            green=(reused["green_passed"], reused["green_total"]),
            guard=None,
            reused=True,
            reused_validation_id=reused["id"],
            reuse_reason="same-head-commands-environment",
            **provenance,
        )

    regenerable = {
        path
        for gate in normalized_environment["isolation"]["regenerable_tracked_paths"]
        for path in gate
    }
    explicit = sorted(set(protected_paths or []) | regenerable)
    protected, protected_source = bv._discover_protected(
        repo_path, base_sha, commands, explicit
    )
    common = {
        "protected": protected,
        "protected_source": protected_source,
        "mode": "checks",
        "red": None,
        "guard": None,
        "reused": False,
        "reused_validation_id": None,
        "reuse_reason": None,
        **provenance,
    }
    tampered = bv._tampered_paths(repo_path, base_sha, head_sha, protected)
    if tampered:
        return bv._refuse_tampered(
            fix_branch_id,
            edge,
            branch,
            tampered,
            "deterministic checks",
            {
                "green_cmd": encoded,
                "green_passed": 0,
                "green_total": total,
                "environment_digest": environment_digest,
                "environment_json": environment_json,
            },
            checks=[],
            green=None,
            before_insert_locked=before_record_locked,
            **common,
        )

    protected_harness_digest = bv._harness_digest(repo_path, base_sha, protected)
    with (
        bv._worktree(
            repo_path,
            head_sha,
            base_sha,
            protected,
            scratch_dir,
            fix_branch_id,
            prefix="branch-validator-checks-",
        ) as (worktree, tested_sha),
        bv._worktree(
            repo_path,
            base_sha,
            base_sha,
            [],
            scratch_dir,
            fix_branch_id,
            prefix="branch-validator-trusted-harness-",
        ) as (trusted_harness_root, _trusted_base_sha),
        tempfile.TemporaryDirectory(
            prefix="validation-runtime-", dir=str(worktree.parent)
        ) as private_root,
    ):
        log_parts = [
            bv._digest_line(protected_harness_digest, base_sha, protected),
            "VALIDATION-MODE: ordered-deterministic-checks (no RED claim)",
            f"VALIDATION-ENVIRONMENT: sha256:{environment_digest} {environment_json}",
        ]
        tracked_inputs, preparation_output = _prepare_validation_worktree(
            worktree, normalized_environment, private_root
        )
        if preparation_output:
            log_parts.append("===== IMMUTABLE PREPARATION =====\n" + preparation_output)
        trusted_harness_sha256 = _tree_digest(
            trusted_harness_root,
            normalized_environment["isolation"]["trusted_harness_paths"],
        )
        log_parts.append(
            "TRUSTED-HARNESS-DIGEST: "
            f"sha256:{trusted_harness_sha256} "
            f"(base {base_sha[:12]}, paths "
            f"{normalized_environment['isolation']['trusted_harness_paths']})"
        )
        returncode, output = _run_validation_vms(
            worktree,
            commands,
            normalized_environment,
            tracked_inputs,
            private_root,
            trusted_harness_root,
            trusted_harness_sha256,
        )
        results, passed_count, passed = _checks_from_guest_exit(
            commands, returncode, normalized_environment["isolation"]["gate_views"]
        )
        log_parts.append(output)
        if not passed:
            for check in results:
                if check["status"] == "skipped":
                    log_parts.append(
                        f"===== CHECK {check['ordinal']}: {check['command']!r} "
                        "(skipped after prior failure) ====="
                    )
        log_digest = bv._store_log("\n".join(log_parts))
        evidence_ids = []

        def record_edge(conn, validation_id):
            if edge is not None:
                evidence_ids.append(
                    bv._record_ranking_evidence_in(
                        conn,
                        fix_branch_id,
                        validation_id=validation_id,
                        tested_sha=tested_sha,
                        outcome="passed" if passed else "failed",
                        standing=edge.standing,
                        workorder_ref=edge.workorder_ref,
                    )
                )

        validation_id = fix_branches.record_validation(
            fix_branch_id,
            tested_sha,
            passed=passed,
            green_cmd=encoded,
            green_passed=passed_count,
            green_total=total,
            log_digest=log_digest,
            environment_digest=environment_digest,
            environment_json=environment_json,
            before_insert_locked=before_record_locked,
            after_insert_locked=record_edge if edge is not None else None,
        )
        return bv._result(
            fix_branch_id,
            edge,
            validation_id,
            tested_sha,
            "passed" if passed else "failed",
            ranking_evidence_id=evidence_ids[0] if evidence_ids else None,
            log_digest=log_digest,
            harness_digest=trusted_harness_sha256,
            protected_harness_digest=protected_harness_digest,
            checks=results,
            green=(passed_count, total),
            **common,
        )
