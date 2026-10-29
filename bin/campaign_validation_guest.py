#!/usr/bin/env python3
"""Trusted supervisor for one deterministic gate in a fresh validation VM."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path

PROTOCOL_SCHEMA_VERSION = 4
MAX_OUTPUT_BYTES = 128 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_ENTRIES = 50_000
MAX_AUDIT_ENTRIES = 100_000
MAX_AUDIT_PATH_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_TREE_BYTES = 8 * 1024 * 1024 * 1024
FAILURE_EXIT_BASE = 20
TIMEOUT_EXIT_BASE = 40
HARNESS_EXIT = 70
CANDIDATE_UID = 1000
CANDIDATE_GID = 1000
_PRIVATE_ROOT = Path("/run/validation-private")
_PRIVATE_ROOT_TOKEN = "{validation-private}"
_STORE_PATH_RE = re.compile(
    r"/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-[^/\x00]+(?:/[^\x00]+)*"
)
_HASH_RE = re.compile(r"[0-9a-f]{64}")


class CandidatePolicyViolation(RuntimeError):
    """Candidate tree shape cannot safely receive a trusted harness mount."""


def _safe_relative(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith("/")
        and "\x00" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def _decode_contract(encoded: str) -> dict:
    try:
        raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
        contract = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("validation contract is not canonical base64 JSON") from exc
    required = {
        "schema_version",
        "command",
        "ordinal",
        "total",
        "process_environment",
        "shell_program",
        "timeout_s",
        "tracked_manifest_sha256",
        "tracked_manifest_entries",
        "immutable_runtime_paths",
        "untracked_output_paths",
        "regenerable_tracked_paths",
        "gate_view",
        "trusted_harness_root",
        "trusted_harness_paths",
        "trusted_harness_sha256",
    }
    if not isinstance(contract, dict) or set(contract) != required:
        raise ValueError("validation contract fields do not match protocol v4")
    if contract["schema_version"] != PROTOCOL_SCHEMA_VERSION:
        raise ValueError("validation contract schema_version must be 4")
    if not isinstance(contract["command"], str) or not contract["command"].strip():
        raise ValueError("validation command must be non-empty")
    ordinal, total = contract["ordinal"], contract["total"]
    if (
        not isinstance(ordinal, int)
        or isinstance(ordinal, bool)
        or not isinstance(total, int)
        or isinstance(total, bool)
        or not 1 <= ordinal <= total <= 16
    ):
        raise ValueError("validation ordinal/total is malformed")
    environment = contract["process_environment"]
    if not isinstance(environment, dict) or any(
        not isinstance(key, str)
        or not key
        or "=" in key
        or "\x00" in key
        or not isinstance(value, str)
        or "\x00" in value
        for key, value in environment.items()
    ):
        raise ValueError("validation process environment is malformed")
    if not isinstance(contract["shell_program"], str) or not _STORE_PATH_RE.fullmatch(
        contract["shell_program"]
    ):
        raise ValueError("validation shell_program must be an immutable store path")
    timeout_s = contract["timeout_s"]
    if (
        not isinstance(timeout_s, int)
        or isinstance(timeout_s, bool)
        or not 1 <= timeout_s <= 7200
    ):
        raise ValueError("validation timeout_s must be between 1 and 7200")
    if not isinstance(
        contract["tracked_manifest_sha256"], str
    ) or not _HASH_RE.fullmatch(contract["tracked_manifest_sha256"]):
        raise ValueError("validation manifest digest is malformed")
    entries = contract["tracked_manifest_entries"]
    if (
        not isinstance(entries, int)
        or isinstance(entries, bool)
        or not 1 <= entries <= MAX_MANIFEST_ENTRIES
    ):
        raise ValueError("validation manifest entry count is malformed")
    for key in (
        "immutable_runtime_paths",
        "untracked_output_paths",
        "regenerable_tracked_paths",
        "trusted_harness_paths",
    ):
        paths = contract[key]
        if (
            not isinstance(paths, list)
            or any(not _safe_relative(path) for path in paths)
            or len(set(paths)) != len(paths)
        ):
            raise ValueError(f"validation {key} is malformed")
    if contract["gate_view"] not in ("candidate-head", "trusted-base"):
        raise ValueError("validation gate_view is malformed")
    harness_root = contract["trusted_harness_root"]
    if (
        not isinstance(harness_root, str)
        or not harness_root.startswith("/")
        or "\x00" in harness_root
        or any(part in (".", "..") for part in harness_root.split("/"))
    ):
        raise ValueError("validation trusted_harness_root is malformed")
    if not contract["trusted_harness_paths"]:
        raise ValueError("validation trusted_harness_paths must be non-empty")
    if not isinstance(
        contract["trusted_harness_sha256"], str
    ) or not _HASH_RE.fullmatch(contract["trusted_harness_sha256"]):
        raise ValueError("validation trusted harness digest is malformed")
    forbidden = {".git", "node_modules"}
    for mutable in (
        contract["untracked_output_paths"] + contract["regenerable_tracked_paths"]
    ):
        if mutable in {"test", "tests"} or any(mutable == path or mutable.startswith(path + "/") for path in forbidden):
            raise ValueError(
                "validation output policies cannot include git, whole test trees or root tools"
            )
        if mutable.split("/", 1)[0] in {"test", "tests"} and not any(
            mutable.startswith(path + "/") for path in contract["trusted_harness_paths"]
        ):
            raise ValueError("test outputs require a protected harness root")
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    if raw != canonical:
        raise ValueError("validation contract JSON is not canonical")
    return contract


def _assert_candidate_cannot_write(path: Path, label: str) -> None:
    stat = os.stat(path, follow_symlinks=False)
    if not path.is_file() or stat.st_mode & 0o022:
        raise RuntimeError(f"trusted {label} file is not root-only")
    child = os.fork()
    if child == 0:
        try:
            os.setgid(CANDIDATE_GID)
            os.setuid(CANDIDATE_UID)
            os.open(path, os.O_WRONLY)
        except PermissionError:
            os._exit(0)
        except OSError:
            os._exit(0)
        os._exit(1)
    _, status = os.waitpid(child, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise RuntimeError(f"candidate UID can write the trusted {label}")


def _load_manifest(contract: dict) -> list[dict]:
    path = os.environ.get("SANDBOX_TRUSTED_CONTROL_FILE", "")
    if path != "/run/env/.trusted-control":
        raise RuntimeError("trusted manifest control path is absent")
    _assert_candidate_cannot_write(Path("/run/env/.exit-code"), "exit status")
    _assert_candidate_cannot_write(Path(path), "manifest")
    stat = os.stat(path, follow_symlinks=False)
    if not 1 <= stat.st_size <= MAX_MANIFEST_BYTES or stat.st_mode & 0o022:
        raise RuntimeError("trusted manifest control file is writable or unbounded")
    # Prove the exact candidate UID cannot open the virtiofs status/control file.
    child = os.fork()
    if child == 0:
        try:
            os.setgid(CANDIDATE_GID)
            os.setuid(CANDIDATE_UID)
            os.open(path, os.O_WRONLY)
        except PermissionError:
            os._exit(0)
        except OSError:
            os._exit(0)
        os._exit(1)
    _, status = os.waitpid(child, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise RuntimeError("candidate UID can write the trusted manifest")
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != contract["tracked_manifest_sha256"]:
        raise RuntimeError("trusted manifest digest disagrees with contract")
    try:
        manifest = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("trusted manifest is not JSON") from exc
    if (
        not isinstance(manifest, list)
        or len(manifest) != contract["tracked_manifest_entries"]
    ):
        raise RuntimeError("trusted manifest entry count disagrees with contract")
    if len(manifest) > MAX_MANIFEST_ENTRIES:
        raise RuntimeError("trusted manifest is too large")
    paths = []
    for item in manifest:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "kind", "mode", "sha256"}
            or not _safe_relative(item["path"])
            or item["kind"] not in ("file", "symlink")
            or not isinstance(item["mode"], int)
            or isinstance(item["mode"], bool)
            or not 0 <= item["mode"] <= 0o777
            or not isinstance(item["sha256"], str)
            or not _HASH_RE.fullmatch(item["sha256"])
        ):
            raise RuntimeError("trusted manifest entry is malformed")
        paths.append(item["path"])
    if len(set(paths)) != len(paths) or paths != sorted(paths, key=os.fsencode):
        raise RuntimeError("trusted manifest paths are not unique and byte-sorted")
    return manifest


def _digest(path: Path, kind: str, *, byte_budget: list[int] | None = None) -> str:
    if kind == "symlink":
        if not path.is_symlink():
            raise RuntimeError(f"tracked symlink changed type: {path}")
        body = os.fsencode(os.readlink(path))
        return hashlib.sha256(body).hexdigest()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"tracked file changed type: {path}")
    if info.st_size > MAX_FILE_BYTES:
        raise RuntimeError(f"tracked file exceeds validation byte limit: {path}")
    if byte_budget is not None:
        byte_budget[0] += info.st_size
        if byte_budget[0] > MAX_TREE_BYTES:
            raise RuntimeError("validation tree exceeds aggregate byte limit")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_runtime(contract: dict) -> None:
    store = Path("/nix/store")
    if not os.path.ismount(store) or not os.statvfs(store).f_flag & os.ST_RDONLY:
        raise RuntimeError("validation Nix store is not an independent read-only mount")
    paths = [contract["shell_program"]]
    paths.extend(contract["process_environment"].get("PATH", "").split(":"))
    for value in paths:
        if not value or not _STORE_PATH_RE.fullmatch(value):
            raise RuntimeError("validation runtime path is not an immutable store path")
        path = Path(value)
        if not path.exists():
            raise RuntimeError(
                f"validation runtime path is absent from guest closure: {value}"
            )
    if not os.access(contract["shell_program"], os.X_OK):
        raise RuntimeError("validation shell is not executable")


def _verify_lower(root: Path, manifest: list[dict]) -> None:
    if not os.statvfs(root).f_flag & os.ST_RDONLY:
        raise RuntimeError("validation source mount is not read-only")
    if not os.path.ismount(root):
        raise RuntimeError("validation source is not an independent mount")
    for item in manifest:
        path = root / item["path"]
        if _digest(path, item["kind"]) != item["sha256"]:
            raise RuntimeError(f"tracked input digest drift: {item['path']}")
        if path.lstat().st_mode & 0o777 != item["mode"]:
            raise RuntimeError(f"tracked input mode drift: {item['path']}")


def _bounded_walk(root: Path):
    """Yield a no-follow tree walk without retaining candidate-sized name lists."""
    stack = [root]
    entries = 0
    path_bytes = 0
    logical_bytes = 0
    while stack:
        directory = stack.pop()
        try:
            iterator = os.scandir(directory)
        except OSError as exc:
            raise RuntimeError(f"cannot inspect validation tree: {directory}") from exc
        with iterator:
            for entry in iterator:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                entries += 1
                path_bytes += len(os.fsencode(relative))
                if entries > MAX_AUDIT_ENTRIES or path_bytes > MAX_AUDIT_PATH_BYTES:
                    raise CandidatePolicyViolation(
                        "validation output tree exceeds entry/path budget"
                    )
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise RuntimeError(
                        f"cannot inspect validation output: {relative}"
                    ) from exc
                if stat.S_ISREG(info.st_mode):
                    logical_bytes += info.st_size
                    if info.st_size > MAX_FILE_BYTES or logical_bytes > MAX_TREE_BYTES:
                        raise CandidatePolicyViolation(
                            "validation output tree exceeds byte budget"
                        )
                if stat.S_ISDIR(info.st_mode):
                    stack.append(path)
                yield path, relative, info


def _tree_digest(root: Path, relative_paths: list[str]) -> str:
    records = []
    byte_budget = [0]
    totals = {"entries": 0, "path_bytes": 0}
    for relative in relative_paths:
        start = root / relative
        if not start.exists() or start.is_symlink():
            if not start.is_symlink():
                raise RuntimeError(f"trusted harness path is absent: {relative}")
        paths = [(start, start.lstat())]
        if start.is_dir() and not start.is_symlink():
            try:
                paths.extend(
                    (path, info) for path, _relative, info in _bounded_walk(start)
                )
            except CandidatePolicyViolation as exc:
                raise RuntimeError("trusted harness exceeds resource budget") from exc
        for path, info in paths:
            item_path = path.relative_to(root).as_posix()
            totals["entries"] += 1
            totals["path_bytes"] += len(os.fsencode(item_path))
            if (
                totals["entries"] > MAX_AUDIT_ENTRIES
                or totals["path_bytes"] > MAX_AUDIT_PATH_BYTES
            ):
                raise RuntimeError("trusted harness exceeds entry/path budget")
            mode = info.st_mode & 0o777
            if stat.S_ISLNK(info.st_mode):
                kind = "symlink"
                body = os.fsencode(os.readlink(path))
                digest = hashlib.sha256(body).hexdigest()
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
                digest = _digest(path, kind, byte_budget=byte_budget)
            elif stat.S_ISDIR(info.st_mode):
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


def _verify_harness(contract: dict) -> Path:
    root = Path(contract["trusted_harness_root"])
    if not os.path.ismount(root) or not os.statvfs(root).f_flag & os.ST_RDONLY:
        raise RuntimeError("trusted harness is not an independent read-only mount")
    actual = _tree_digest(root, contract["trusted_harness_paths"])
    if actual != contract["trusted_harness_sha256"]:
        raise RuntimeError("trusted harness digest drift")
    return root


def _copy_trusted_directory(source: Path, destination: Path) -> None:
    """Two-pass bounded, no-follow copy of an exact immutable harness tree."""
    source_mode = source.lstat().st_mode
    if not stat.S_ISDIR(source_mode):
        raise RuntimeError("trusted harness snapshot source is not a directory")
    try:
        for _path, _relative, info in _bounded_walk(source):
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                raise RuntimeError("trusted harness has a symlink or special object")
    except CandidatePolicyViolation as exc:
        raise RuntimeError("trusted harness exceeds resource budget") from exc

    destination.mkdir(mode=source_mode & 0o777, parents=True, exist_ok=False)
    destination.chmod(source_mode & 0o777)
    try:
        entries = _bounded_walk(source)
        for path, relative, info in entries:
            target = destination / relative
            if stat.S_ISDIR(info.st_mode):
                target.mkdir(mode=info.st_mode & 0o777, parents=True, exist_ok=False)
                target.chmod(info.st_mode & 0o777)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("trusted harness changed during snapshot")
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open("rb") as input_stream, target.open("xb") as output_stream:
                while chunk := input_stream.read(1024 * 1024):
                    output_stream.write(chunk)
                output_stream.flush()
                os.fsync(output_stream.fileno())
            target.chmod(info.st_mode & 0o777)
    except CandidatePolicyViolation as exc:
        raise RuntimeError("trusted harness exceeds resource budget") from exc


def _seed_writable_directory_scaffold(
    lower: Path,
    upper: Path,
    immutable_paths: list[str],
    writable_paths: list[str],
) -> set[str]:
    """Seed only existing ancestors needed by declared gate outputs.

    Pre-seeding the entire lower tree both grants needless directory write access and
    makes ordinary lower lookups mark unrelated upper directories as impure.  The
    candidate may create output leaves, but every pre-existing ancestor it must
    traverse is copied into the upper with the exact lower mode and candidate owner.
    """
    immutable = tuple(immutable_paths)
    lower_mode = lower.lstat().st_mode & 0o777
    upper.chmod(lower_mode)
    os.chown(upper, CANDIDATE_UID, CANDIDATE_GID)
    scaffold: set[str] = set()
    for writable in writable_paths:
        parts = Path(writable).parts
        for depth in range(1, len(parts) + 1):
            relative = Path(*parts[:depth])
            relative_text = relative.as_posix()
            source = lower / relative
            try:
                source_mode = source.lstat().st_mode
            except FileNotFoundError:
                break
            if stat.S_ISLNK(source_mode):
                raise RuntimeError(
                    f"validation output ancestor is a symlink: {relative_text}"
                )
            if not stat.S_ISDIR(source_mode):
                if depth != len(parts):
                    raise RuntimeError(
                        f"validation output ancestor is not a directory: {relative_text}"
                    )
                break
            if any(
                relative_text == item or relative_text.startswith(item + "/")
                for item in immutable
            ):
                raise RuntimeError(
                    f"validation output overlaps immutable runtime path: {relative_text}"
                )
            scaffold.add(relative_text)
    for relative_text in sorted(
        scaffold, key=lambda item: (item.count("/"), os.fsencode(item))
    ):
        source = lower / relative_text
        target = upper / relative_text
        target.mkdir(parents=True, exist_ok=True)
        target.chmod(source.lstat().st_mode & 0o777)
        os.chown(target, CANDIDATE_UID, CANDIDATE_GID)
    return scaffold


def _trusted_mount_target(merged: Path, relative: str, source: Path) -> Path:
    """Return a no-symlink, type-compatible target beneath the merged tree."""
    target = merged
    for part in Path(relative).parts:
        target = target / part
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError as exc:
            raise CandidatePolicyViolation(
                f"candidate removed trusted harness path: {relative}"
            ) from exc
        if stat.S_ISLNK(mode):
            raise CandidatePolicyViolation(
                f"candidate made trusted harness path a symlink: {relative}"
            )
    if source.is_dir() != target.is_dir() or source.is_file() != target.is_file():
        raise CandidatePolicyViolation(
            f"candidate changed trusted harness path type: {relative}"
        )
    try:
        target.relative_to(merged)
    except ValueError as exc:
        raise CandidatePolicyViolation(
            "trusted harness target escaped worktree"
        ) from exc
    return target


def _seed_regenerable_files(lower: Path, upper: Path, paths: list[str]) -> None:
    """Allow in-place regeneration; the final audit still requires exact identity."""
    total_bytes = 0
    for relative in paths:
        source, target = lower / relative, upper / relative
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("regenerable tracked path must be a regular file")
        total_bytes += info.st_size
        if info.st_size > MAX_FILE_BYTES or total_bytes > MAX_TREE_BYTES:
            raise RuntimeError("regenerable tracked files exceed resource budget")
        with source.open("rb") as input_stream, target.open("xb") as output_stream:
            shutil.copyfileobj(input_stream, output_stream, length=1024 * 1024)
        target.chmod(info.st_mode & 0o777)
        os.chown(target, CANDIDATE_UID, CANDIDATE_GID)


def _prepare_harness_outputs(
    source: Path, outputs: list[str], regenerable: list[str]
) -> list[Path]:
    """Make output ancestors writable; return source files needing read-only mounts.

    Output leaves are not mount points: fixture helpers must be able to remove
    and recreate them. Existing source files are pinned separately by the caller.
    Paths here are relative to this private, root-owned harness snapshot.
    """
    entries = list(_bounded_walk(source))
    files = {relative for _path, relative, info in entries if stat.S_ISREG(info.st_mode)}
    for output in outputs:
        if any(item == output or item.startswith(output + "/") for item in files):
            raise RuntimeError(f"untracked harness output shadows source: {output}")
    if any(item not in files for item in regenerable):
        raise RuntimeError("regenerable harness output is not a source file")
    writable_directories = {source}
    for output in outputs + regenerable:
        if not _safe_relative(output):
            raise RuntimeError("unsafe harness output path")
        target = source
        for part in Path(output).parts[:-1]:
            target = target / part
            if not target.exists():
                break
            if not target.is_dir() or target.is_symlink():
                raise RuntimeError("unsafe harness output ancestor")
            writable_directories.add(target)
    protected = []
    for path, relative, info in entries:
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise RuntimeError("harness output snapshot has a symlink or special object")
        if stat.S_ISREG(info.st_mode):
            if relative in regenerable:
                os.chown(path, CANDIDATE_UID, CANDIDATE_GID)
            else:
                protected.append(path)
        elif any(relative == output or relative.startswith(output + "/") for output in outputs):
            writable_directories.add(path)
    for path in writable_directories:
        os.chown(path, CANDIDATE_UID, CANDIDATE_GID)
    return protected


def _audit_harness_outputs(source: Path, baseline: Path, outputs: list[str]) -> list[str]:
    """Verify every baseline object and reject undeclared additions to the copy."""
    original = {relative: (path, info) for path, relative, info in _bounded_walk(baseline)}
    current = {relative: (path, info) for path, relative, info in _bounded_walk(source)}
    violations = set(original) - set(current)
    for relative, (path, info) in current.items():
        if _has_forbidden_overlay_metadata(
            path, info.st_mode, os.listxattr(path, follow_symlinks=False)
        ) or not (
            stat.S_ISREG(info.st_mode)
            or stat.S_ISDIR(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
        ):
            violations.add(relative)
        if relative not in original:
            if not _path_allowed(relative, outputs):
                violations.add(relative)
            elif not any(relative == item or relative.startswith(item + "/") for item in outputs):
                if not stat.S_ISDIR(info.st_mode):
                    violations.add(relative)
            continue
        old_path, old_info = original[relative]
        if stat.S_IFMT(info.st_mode) != stat.S_IFMT(old_info.st_mode) or info.st_mode & 0o7777 != old_info.st_mode & 0o7777:
            violations.add(relative)
        elif stat.S_ISREG(info.st_mode):
            if _digest(path, "file") != _digest(old_path, "file"):
                violations.add(relative)
        elif not stat.S_ISDIR(info.st_mode):
            violations.add(relative)
    if source.lstat().st_mode & 0o7777 != baseline.lstat().st_mode & 0o7777:
        violations.add(".")
    return sorted(violations, key=os.fsencode)


def _harness_mount_plan(source: Path, outputs: list[str], regenerable: list[str]):
    """Pin source directory names as well as contents, without pinning outputs.

    A read-only file mount alone still allows its parent directory to be renamed.
    Writable ancestors therefore get directory mounts, while unrelated subtrees
    get one read-only mount rather than a separate mount for every source file.
    """
    plan = [(".", False)]
    protected = []
    entries = sorted(_bounded_walk(source), key=lambda item: (item[1].count("/"), item[1]))
    for _path, relative, info in entries:
        if any(relative.startswith(root + "/") for root in protected):
            continue
        if any(relative == output or relative.startswith(output + "/") for output in outputs):
            continue
        if stat.S_ISDIR(info.st_mode):
            writable = any(item.startswith(relative + "/") for item in outputs + regenerable)
            plan.append((relative, not writable))
            if not writable:
                protected.append(relative)
        elif stat.S_ISREG(info.st_mode):
            if relative not in regenerable:
                plan.append((relative, True))
        else:
            raise CandidatePolicyViolation("harness mount plan has a symlink or special object")
    return plan


def _protect_harness_mounts(mount: str, source: Path, target: Path, outputs: list[str], regenerable: list[str]) -> None:
    plan = _harness_mount_plan(source, outputs, regenerable)
    print(f"VALIDATION-STAGE: protect harness with {len(plan)} mounts", flush=True)
    for relative, read_only in plan:
        destination = target / relative
        origin = source / relative if read_only else destination
        subprocess.run([mount, "--bind", str(origin), str(destination)], check=True)
        if read_only:
            subprocess.run([mount, "-o", "remount,bind,ro", str(destination)], check=True)


def _mount_overlay(
    lower: Path,
    immutable_paths: list[str],
    gate_view: str,
    trusted_harness: Path,
    trusted_harness_paths: list[str],
    untracked_output_paths: list[str],
    regenerable_tracked_paths: list[str],
) -> tuple[Path, Path]:
    mount = shutil.which("mount")
    if not mount:
        raise RuntimeError("validation guest has no mount program")
    upper, work, merged = (_PRIVATE_ROOT / name for name in ("upper", "work", "merged"))
    for path in (upper, work, merged):
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
    _seed_writable_directory_scaffold(
        lower, upper, immutable_paths, untracked_output_paths + regenerable_tracked_paths
    )
    _seed_regenerable_files(lower, upper, regenerable_tracked_paths)
    subprocess.run(
        [
            mount,
            "-t",
            "overlay",
            "overlay",
            "-o",
            f"lowerdir={lower},upperdir={upper},workdir={work}",
            str(merged),
        ],
        check=True,
    )
    for relative in immutable_paths:
        source, target = lower / relative, merged / relative
        if not source.exists() or source.is_symlink():
            raise RuntimeError(
                f"immutable runtime path is absent or unsafe: {relative}"
            )
        subprocess.run([mount, "--bind", str(source), str(target)], check=True)
        subprocess.run([mount, "-o", "remount,bind,ro", str(target)], check=True)
    if gate_view == "trusted-base":
        trusted_view_root = _PRIVATE_ROOT / "trusted-view"
        # The candidate must only reach the copy through its protected mounts,
        # never through an alternate path to the underlying writable snapshot.
        trusted_view_root.mkdir(mode=0o700)
        for relative in trusted_harness_paths:
            print(f"VALIDATION-STAGE: prepare trusted path {relative}", flush=True)
            start = trusted_harness / relative
            try:
                start_mode = start.lstat().st_mode
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"trusted harness path cannot be mounted: {relative}"
                ) from exc
            if stat.S_ISLNK(start_mode) or not (
                stat.S_ISREG(start_mode) or stat.S_ISDIR(start_mode)
            ):
                raise RuntimeError(
                    f"trusted harness path cannot be mounted: {relative}"
                )
            source = start
            nested_outputs = [
                item
                for item in untracked_output_paths
                if item.startswith(relative + "/")
            ]
            nested_regenerable = [
                item for item in regenerable_tracked_paths
                if item.startswith(relative + "/")
            ]
            if stat.S_ISDIR(start_mode):
                source = trusted_view_root / relative
                _copy_trusted_directory(start, source)
                if nested_outputs or nested_regenerable:
                    _prepare_harness_outputs(
                        source,
                        [Path(item).relative_to(relative).as_posix() for item in nested_outputs],
                        [Path(item).relative_to(relative).as_posix() for item in nested_regenerable],
                    )
            target = _trusted_mount_target(merged, relative, source)
            subprocess.run([mount, "--bind", str(source), str(target)], check=True)
            if nested_outputs or nested_regenerable:
                _protect_harness_mounts(
                    mount, source, target,
                    [Path(item).relative_to(relative).as_posix() for item in nested_outputs],
                    [Path(item).relative_to(relative).as_posix() for item in nested_regenerable],
                )
            else:
                subprocess.run([mount, "-o", "remount,bind,ro", str(target)], check=True)
    elif gate_view == "candidate-head":
        for relative in trusted_harness_paths:
            outputs = [
                item for item in untracked_output_paths + regenerable_tracked_paths
                if item.startswith(relative + "/")
            ]
            if not outputs:
                continue
            start = lower / relative
            if not start.is_dir() or start.is_symlink():
                raise CandidatePolicyViolation("candidate harness output root is unsafe")
            for path, suffix, info in _bounded_walk(start):
                item = relative + "/" + suffix
                if stat.S_ISDIR(info.st_mode):
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise CandidatePolicyViolation("candidate harness has a symlink or special object")
                if any(item == output or item.startswith(output + "/") for output in untracked_output_paths):
                    raise CandidatePolicyViolation(f"untracked harness output shadows source: {item}")
                if item in regenerable_tracked_paths:
                    continue
                _trusted_mount_target(merged, item, path)
            _protect_harness_mounts(
                mount, start, merged / relative,
                [Path(item).relative_to(relative).as_posix() for item in untracked_output_paths if item.startswith(relative + "/")],
                [Path(item).relative_to(relative).as_posix() for item in regenerable_tracked_paths if item.startswith(relative + "/")],
            )
    else:
        raise RuntimeError("unknown validation gate view")
    return merged, upper


def _path_allowed(path: str, allowed: list[str]) -> bool:
    return any(
        path == item or path.startswith(item + "/") or item.startswith(path + "/")
        for item in allowed
    )


def _has_forbidden_overlay_metadata(
    path: Path, path_mode: int, xattrs: list[str]
) -> bool:
    """Accept only OverlayFS's measured copy-up bookkeeping, never redirect policy."""
    for name in xattrs:
        if name.startswith("user.overlay."):
            return True
        if not name.startswith("trusted.overlay."):
            continue
        try:
            value = os.getxattr(path, name, follow_symlinks=False)
        except OSError as exc:
            raise RuntimeError(
                f"cannot inspect validation overlay metadata value: {path}"
            ) from exc
        if name == "trusted.overlay.origin":
            # Linux emits either an opaque lower-file handle or an empty value
            # for a legitimate directory copy-up, depending on origin/index
            # tracking.  The trusted namespace is kernel-only; keep it bounded.
            if len(value) > 4096:
                return True
            continue
        if name == "trusted.overlay.impure":
            if not stat.S_ISDIR(path_mode) or value != b"y":
                return True
            continue
        # redirect, metacopy, opaque and all future overlay controls are denied.
        return True
    return False


def _audit_upper(
    upper: Path,
    manifest: list[dict],
    immutable: list[str],
    untracked_allowed: list[str],
    regenerable_tracked: list[str],
) -> list[str]:
    tracked = {item["path"]: item for item in manifest}
    violations = []
    for path, relative, path_stat in _bounded_walk(upper):
        exact_tracked = relative in tracked
        tracked_descendant = any(item.startswith(relative + "/") for item in tracked)
        touches_immutable = any(
            relative == item or relative.startswith(item + "/") for item in immutable
        )
        forbidden_metadata = False
        try:
            xattrs = os.listxattr(path, follow_symlinks=False)
        except OSError as exc:
            raise RuntimeError(
                f"cannot inspect validation overlay metadata: {relative}"
            ) from exc
        forbidden_metadata = _has_forbidden_overlay_metadata(
            path, path_stat.st_mode, xattrs
        )
        if stat.S_ISCHR(path_stat.st_mode):
            forbidden_metadata = True
        harmless_scaffold = False
        exact_regeneration = False
        if exact_tracked and relative in regenerable_tracked and not forbidden_metadata:
            item = tracked[relative]
            try:
                exact_regeneration = (
                    _digest(path, item["kind"]) == item["sha256"]
                    and path.lstat().st_mode & 0o777 == item["mode"]
                )
            except (OSError, RuntimeError):
                exact_regeneration = False
        if (
            tracked_descendant
            and not exact_tracked
            and path.is_dir()
            and not forbidden_metadata
        ):
            lower = Path.cwd() / relative
            try:
                harmless_scaffold = (
                    lower.is_dir()
                    and path.lstat().st_mode & 0o7777 == lower.lstat().st_mode & 0o7777
                )
            except OSError:
                harmless_scaffold = False
        if (
            (exact_tracked and not exact_regeneration)
            or touches_immutable
            or forbidden_metadata
            or (tracked_descendant and not harmless_scaffold)
            or (
                not tracked_descendant
                and not exact_tracked
                and not _path_allowed(relative, untracked_allowed)
            )
        ):
            violations.append(relative)
    return sorted(set(violations), key=os.fsencode)


class _BoundedCapture:
    def __init__(self):
        self.head = bytearray()
        self.tail: deque[bytes] = deque()
        self.tail_size = 0
        self.total = 0

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        head_limit = MAX_OUTPUT_BYTES // 6
        if len(self.head) < head_limit:
            take = min(len(chunk), head_limit - len(self.head))
            self.head.extend(chunk[:take])
            chunk = chunk[take:]
        if chunk:
            self.tail.append(chunk)
            self.tail_size += len(chunk)
            tail_limit = MAX_OUTPUT_BYTES - head_limit
            while self.tail_size > tail_limit:
                excess = self.tail_size - tail_limit
                first = self.tail[0]
                if len(first) <= excess:
                    self.tail.popleft()
                    self.tail_size -= len(first)
                else:
                    self.tail[0] = first[excess:]
                    self.tail_size -= excess

    def render(self) -> str:
        tail = b"".join(self.tail)
        if self.total <= MAX_OUTPUT_BYTES:
            body = bytes(self.head) + tail
        else:
            kept_tail = tail
            while True:
                omitted = self.total - len(self.head) - len(kept_tail)
                marker = (
                    f"\n[... {omitted} candidate-output byte(s) omitted ...]\n"
                ).encode()
                tail_budget = max(0, MAX_OUTPUT_BYTES - len(self.head) - len(marker))
                next_tail = tail[-tail_budget:] if tail_budget else b""
                if len(next_tail) == len(kept_tail):
                    body = bytes(self.head) + marker + kept_tail
                    break
                kept_tail = next_tail
        # Dropping malformed byte fragments keeps the rendered UTF-8 payload
        # within the same exact byte cap while preserving valid diagnostic text.
        return body.decode(errors="ignore")


def _private_environment(policy: dict[str, str]) -> dict[str, str]:
    _PRIVATE_ROOT.mkdir(mode=0o711, parents=True, exist_ok=True)
    _PRIVATE_ROOT.chmod(0o711)
    environment = {
        key: value.replace(_PRIVATE_ROOT_TOKEN, str(_PRIVATE_ROOT))
        for key, value in policy.items()
    }
    private_directories = {
        environment[key]
        for key in ("HOME", "TMPDIR", "NPM_CONFIG_LOGS_DIR", "npm_config_logs_dir")
        if key in environment
    }
    for value in private_directories:
        path = Path(value)
        try:
            path.relative_to(_PRIVATE_ROOT)
        except ValueError as exc:
            raise RuntimeError("candidate private directory escaped its root") from exc
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.chmod(0o700)
        os.chown(path, CANDIDATE_UID, CANDIDATE_GID)
    return environment


def _seed_private_npm_cache(
    merged: Path, environment: dict[str, str], immutable_paths: list[str]
) -> None:
    """Seed npm's writable index from the protected cache before candidate execution."""
    destination = _PRIVATE_ROOT / "tmp" / "npm-cache"
    cache_paths = {
        environment[key]
        for key in ("NPM_CONFIG_CACHE", "npm_config_cache")
        if key in environment
    }
    if str(destination) not in cache_paths:
        return
    if cache_paths != {str(destination)} or ".npm-cache" not in immutable_paths:
        raise RuntimeError("private npm cache requires one protected seed")
    if Path(environment["TMPDIR"]) != destination.parent:
        raise RuntimeError("private npm cache must be inside candidate TMPDIR")
    _copy_trusted_directory(merged / ".npm-cache", destination)
    for path, _relative, info in _bounded_walk(destination):
        path.chmod(0o700 if stat.S_ISDIR(info.st_mode) else 0o600)
        os.chown(path, CANDIDATE_UID, CANDIDATE_GID)
    destination.chmod(0o700)
    os.chown(destination, CANDIDATE_UID, CANDIDATE_GID)


def _run(
    command: str,
    *,
    ordinal: int,
    shell_program: str,
    environment: dict[str, str],
    timeout_s: int,
    working_directory: Path,
):
    if os.geteuid() != 0 or os.environ.get("SANDBOX_TRUSTED_SUPERVISOR") != "1":
        raise RuntimeError("validation guest requires the trusted root supervisor")
    systemd_run, systemctl = shutil.which("systemd-run"), shutil.which("systemctl")
    env_program = shutil.which("env", path=environment.get("PATH"))
    if not systemd_run or not systemctl or not env_program:
        raise RuntimeError("validation guest is missing its systemd/env runtime")
    unit = f"campaign-validation-{os.getpid()}-{ordinal}.service"
    argv = [
        systemd_run,
        "--quiet",
        "--wait",
        "--pipe",
        "--collect",
        "--unit",
        unit.removesuffix(".service"),
        "--service-type=exec",
        "--property=User=agent",
        "--property=Group=agent",
        f"--property=WorkingDirectory={working_directory}",
        f"--property=RuntimeMaxSec={timeout_s}s",
        "--property=KillMode=control-group",
        "--property=TimeoutStopSec=5s",
        "--property=NoNewPrivileges=yes",
        "--property=PrivateNetwork=yes",
        "--property=PrivateDevices=yes",
        "--property=RestrictNamespaces=yes",
        "--property=CapabilityBoundingSet=",
        "--property=AmbientCapabilities=",
        "--property=RestrictSUIDSGID=yes",
        "--property=ProtectControlGroups=yes",
        "--property=ProtectKernelTunables=yes",
        "--property=ProtectKernelModules=yes",
        "--property=ProtectKernelLogs=yes",
        "--property=ProtectProc=invisible",
        "--property=ProtectSystem=strict",
        "--property=ProtectHome=yes",
        "--property=LockPersonality=yes",
        "--property=RestrictRealtime=yes",
        "--property=RemoveIPC=yes",
        "--property=SystemCallArchitectures=native",
        # SDK preview/port tests need TCP within the isolated namespace.
        # PrivateNetwork and the offline VM still prevent external networking.
        "--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        f"--property=ReadWritePaths={working_directory}",
        f"--property=ReadWritePaths={environment['HOME']}",
        f"--property=ReadWritePaths={environment['TMPDIR']}",
        # Build outputs must retain ordinary 0644/0755 source-tree modes.
        # HOME, TMPDIR and the cache remain explicitly private (0700).
        "--property=UMask=0022",
        "--",
        env_program,
        "-i",
        *(f"{key}={value}" for key, value in sorted(environment.items())),
        shell_program,
        "-c",
        command,
    ]
    process = subprocess.Popen(
        argv,
        cwd="/",
        env={
            "PATH": os.environ.get("PATH", "/run/current-system/sw/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        },
        # The guest supervisor has a serial TTY. Deterministic checks must not
        # inherit it and wait for interactive prompts (e.g. rm on protected files).
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    capture = _BoundedCapture()
    assert process.stdout is not None

    def pump_output() -> None:
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                return
            capture.add(chunk)

    reader = threading.Thread(target=pump_output, daemon=True)
    reader.start()
    timed_out = False
    returncode = None
    try:
        returncode = process.wait(timeout=timeout_s + 15)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        returncode = process.wait()
    finally:
        subprocess.run(
            [systemctl, "kill", "--kill-who=all", "--signal=KILL", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        process.stdout.close()
        reader.join(timeout=5)
        if reader.is_alive():
            raise RuntimeError(
                "validation candidate output reader did not stop after cgroup kill"
            )
        if returncode not in (None, 0):
            journalctl = shutil.which("journalctl")
            if journalctl:
                try:
                    journal = subprocess.run(
                        [journalctl, "--unit", unit, "--no-pager", "--output=short-monotonic", "--lines=40"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=5,
                        check=False,
                    )
                    if journal.stdout:
                        capture.add(b"\nVALIDATION-SERVICE-JOURNAL:\n" + journal.stdout[-16_384:])
                except (OSError, subprocess.SubprocessError) as exc:
                    capture.add(f"\nCould not read validation service journal: {type(exc).__name__}\n".encode())
        subprocess.run(
            [systemctl, "stop", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    return returncode, timed_out, capture.render()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--contract-b64", required=True)
    args = parser.parse_args(argv)
    try:
        contract = _decode_contract(args.contract_b64)
        manifest = _load_manifest(contract)
        environment = _private_environment(contract["process_environment"])
        _verify_runtime(contract)
        lower = Path.cwd()
        print("VALIDATION-STAGE: verify immutable inputs", flush=True)
        _verify_lower(lower, manifest)
        trusted_harness = _verify_harness(contract)
        print("VALIDATION-STAGE: construct test view", flush=True)
        merged, upper = _mount_overlay(
            lower,
            contract["immutable_runtime_paths"],
            contract["gate_view"],
            trusted_harness,
            contract["trusted_harness_paths"],
            contract["untracked_output_paths"],
            contract["regenerable_tracked_paths"],
        )
        print("VALIDATION-STAGE: seed private npm cache", flush=True)
        _seed_private_npm_cache(
            merged, environment, contract["immutable_runtime_paths"]
        )
        print("VALIDATION-STAGE: test view ready", flush=True)
    except CandidatePolicyViolation as exc:
        ordinal = contract.get("ordinal", 1)
        print(f"VALIDATION-POLICY-VIOLATION: {exc}", file=sys.stderr)
        return FAILURE_EXIT_BASE + ordinal
    except (
        KeyError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"validation guest boundary failure: {exc}", file=sys.stderr)
        return HARNESS_EXIT
    ordinal = contract["ordinal"]
    print(
        f"VALIDATION-GUEST-PROTOCOL: v4 gate {ordinal}/{contract['total']} view={contract['gate_view']}"
    )
    try:
        print("VALIDATION-STAGE: execute check", flush=True)
        returncode, timed_out, output = _run(
            contract["command"],
            ordinal=ordinal,
            shell_program=contract["shell_program"],
            environment=environment,
            timeout_s=contract["timeout_s"],
            working_directory=merged,
        )
        print("VALIDATION-STAGE: audit check outputs", flush=True)
        violations = _audit_upper(
            upper,
            manifest,
            contract["immutable_runtime_paths"],
            contract["untracked_output_paths"],
            contract["regenerable_tracked_paths"],
        )
        if contract["gate_view"] == "trusted-base":
            for relative in contract["trusted_harness_paths"]:
                source = _PRIVATE_ROOT / "trusted-view" / relative
                if source.is_dir():
                    outputs = [
                        Path(item).relative_to(relative).as_posix()
                        for item in contract["untracked_output_paths"]
                        if item.startswith(relative + "/")
                    ]
                    violations.extend(
                        f"{relative}/{item}"
                        for item in _audit_harness_outputs(source, trusted_harness / relative, outputs)
                    )
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"validation guest infrastructure failure: {exc}", file=sys.stderr)
        return HARNESS_EXIT
    label = "timed out" if timed_out else f"exit {returncode}"
    print(f"===== CHECK {ordinal}: {contract['command']!r} ({label}) =====")
    if output:
        print(output, end="" if output.endswith("\n") else "\n")
    if violations:
        print("VALIDATION-POLICY-VIOLATION: " + ", ".join(violations[:32]))
        return FAILURE_EXIT_BASE + ordinal
    if timed_out:
        return TIMEOUT_EXIT_BASE + ordinal
    return 0 if returncode == 0 else FAILURE_EXIT_BASE + ordinal


if __name__ == "__main__":
    raise SystemExit(main())
