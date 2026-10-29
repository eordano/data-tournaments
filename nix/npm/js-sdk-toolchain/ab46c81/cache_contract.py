#!/usr/bin/env python3
"""Build and audit the exact offline npm-cache input for js-sdk-toolchain.

This tool never performs network I/O. Enriched locks are a separately reviewed,
committed input. The generated alias lock exists only to make
prefetch-npm-deps v2 cache every real name/version pair and both normalized
packument variants without collapsing packages that occur at multiple versions.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import re
import selectors
import signal
import time
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

MAX_JSON_BYTES = 64 * 1024 * 1024
MAX_CACHE_ENTRIES = 250_000
MAX_PACKAGE_VERSIONS = 100_000
MAX_CACHE_INDEX_BYTES = 256 * 1024 * 1024
MAX_CACHE_CONTENT_BYTES = 8 * 1024 * 1024 * 1024
MAX_TARBALL_BYTES = 256 * 1024 * 1024
MAX_TARBALL_EXPANDED_BYTES = 1024 * 1024 * 1024
MAX_TARBALL_ENTRIES = 250_000
MAX_TARBALL_PATH_BYTES = 64 * 1024 * 1024
MAX_INSTALL_LOG_BYTES = 1024 * 1024
INSTALL_LOG_TAIL_BYTES = 16 * 1024
REGISTRY_ORIGIN = "https://registry.npmjs.org"
CORGI_ACCEPT = (
    "application/vnd.npm.install-v1+json; q=1.0, application/json; q=0.8, */*"
)
FULL_ACCEPT = "application/json"
EXPECTED_FLOWS = (
    "ecs",
    "react-ecs",
    "sdk-commands",
    "sdk",
    "playground-assets",
)
FIXTURE_FLOWS = (
    "dcl-test-lib-integration",
    "ecs7-composite",
    "ecs7-scene",
    "ecs7-ui-ethereum",
    "sdk7-humming-birds-sync",
    "sdk7-smart-wearable",
    "side-effect-free-build",
    "simple-scene",
    "simple-scene-with-bundled",
    "simple-scene-with-library",
    "snapshots",
)
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_SRI = re.compile(r"(sha1|sha256|sha384|sha512)-([A-Za-z0-9+/]+={0,2})")
_HASH = {
    "sha1": hashlib.sha1,
    "sha256": hashlib.sha256,
    "sha384": hashlib.sha384,
    "sha512": hashlib.sha512,
}
_HASH_RANK = {"sha1": 1, "sha256": 2, "sha384": 3, "sha512": 4}
_NPM_NAME_COMPONENT = r"[a-z0-9](?:[a-z0-9._~-]*[a-z0-9])?"
_NPM_NAME = re.compile(
    rf"(?:@{_NPM_NAME_COMPONENT}/{_NPM_NAME_COMPONENT}|{_NPM_NAME_COMPONENT})"
)
_SEMVER = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_INDEX_COMPONENT = re.compile(r"[0-9a-f]{2}")
_INDEX_LEAF = re.compile(r"[0-9a-f]{60}")
_SENSITIVE_CONFIG_TOKENS = frozenset(
    {
        "auth",
        "authentication",
        "authorization",
        "cookie",
        "password",
        "token",
        "username",
    }
)
REQUIRED_CONTROLLER_DOCUMENTS = frozenset(
    {
        "packages/@dcl/js-runtime/package.json",
        ".syncpackrc.json",
        "Makefile",
        "jest.config.js",
        "scripts/build.spec.ts",
        "scripts/common.ts",
        "scripts/helpers.ts",
        "scripts/protocol-buffer-generation/componentSchemaTemplate.ts",
        "scripts/protocol-buffer-generation/generateComponent.ts",
        "scripts/protocol-buffer-generation/generateExportedTypes.ts",
        "scripts/protocol-buffer-generation/generateIndex.ts",
        "scripts/protocol-buffer-generation/generateProtocolBuffer.ts",
        "scripts/protocol-buffer-generation/generateProtocolTypes.ts",
        "scripts/protocol-buffer-generation/index.ts",
        "scripts/protocol-buffer-generation/protoConst.ts",
        "scripts/rpc-api-generation/index.ts",
        "scripts/rpc-api-generation/src/tsconfig.module.json",
        "scripts/utils/compareFolder.ts",
        "scripts/utils/getFilePathsSync.ts",
        "scripts/utils/shellCommand.ts",
        "scripts/utils/snakeToPascal.ts",
        "scripts/utils/stringParser.ts",
        "test/ecs/setup.ts",
    }
)
_PACKAGE_MAP_FIELDS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "engines",
    "scripts",
)
_PACKAGE_LIST_FIELDS = ("cpu", "os")
_PACKAGE_LOCK_FLAGS = (
    "dev",
    "devOptional",
    "hasInstallScript",
    "inBundle",
    "optional",
    "peer",
)
_ROOT_LOCK_FIELDS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "bundleDependencies",
    "bin",
    "engines",
    "os",
    "cpu",
)


class ContractError(RuntimeError):
    """A source, lock, cache, or generated-artifact contract was violated."""


class _Budget:
    def __init__(self, label: str, limit: int) -> None:
        self.label = label
        self.limit = limit
        self.used = 0

    def add(self, amount: int) -> None:
        if amount < 0 or self.used + amount > self.limit:
            raise ContractError(f"{self.label} exceeds its aggregate byte budget")
        self.used += amount


def _directory_flags() -> int:
    required = ("O_DIRECTORY", "O_NOFOLLOW")
    if any(not hasattr(os, name) for name in required):
        raise ContractError("O_DIRECTORY and O_NOFOLLOW are required")
    return os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _directory(path: Path, *, label: str) -> Iterator[int]:
    try:
        fd = os.open(path, _directory_flags())
    except OSError as exc:
        raise ContractError(f"{label} is not a safe directory") from exc
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ContractError(f"{label} is not a directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory_beneath(root_fd: int, relative: str, *, label: str) -> Iterator[int]:
    parent_fd, leaf = _open_parent_beneath(root_fd, relative, label=label)
    try:
        try:
            fd = os.open(leaf, _directory_flags(), dir_fd=parent_fd)
        except OSError as exc:
            raise ContractError(f"{label} is not a safe directory") from exc
    finally:
        os.close(parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _open_parent_beneath(root_fd: int, relative: str, *, label: str) -> tuple[int, str]:
    safe = _safe_relative(relative, label=label)
    parts = PurePosixPath(safe).parts
    current = os.dup(root_fd)
    try:
        for component in parts[:-1]:
            try:
                following = os.open(component, _directory_flags(), dir_fd=current)
            except OSError as exc:
                raise ContractError(f"{label} has an unsafe parent component") from exc
            os.close(current)
            current = following
        return current, parts[-1]
    except BaseException:
        os.close(current)
        raise


@contextmanager
def _open_regular_beneath(
    root_fd: int,
    relative: str,
    *,
    label: str,
    limit: int = MAX_JSON_BYTES,
) -> Iterator[tuple[int, os.stat_result]]:
    parent_fd, leaf = _open_parent_beneath(root_fd, relative, label=label)
    try:
        try:
            fd = os.open(
                leaf,
                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            raise ContractError(f"cannot open regular input: {label}") from exc
    finally:
        os.close(parent_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ContractError(f"input is not a bounded regular file: {label}")
        yield fd, before
    finally:
        os.close(fd)


def _read_open_regular(
    fd: int,
    before: os.stat_result,
    *,
    label: str,
    budget: _Budget | None = None,
) -> bytes:
    if budget is not None:
        budget.add(before.st_size)
    chunks: list[bytes] = []
    remaining = before.st_size
    while remaining:
        chunk = os.read(fd, min(1024 * 1024, remaining))
        if not chunk:
            raise ContractError(f"input ended early: {label}")
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(fd, 1):
        raise ContractError(f"input grew while reading: {label}")
    after = os.fstat(fd)
    if (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    ) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ContractError(f"input changed while reading: {label}")
    return b"".join(chunks)


def _stable_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        info.st_mtime_ns,
    )


def _assert_path_identity(path: Path, fd: int, *, label: str) -> None:
    try:
        current = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise ContractError(f"{label} changed during verification") from exc
    if _stable_identity(current) != _stable_identity(os.fstat(fd)):
        raise ContractError(f"{label} changed during verification")


def _assert_regular_identity_beneath(
    root_fd: int, relative: str, before: os.stat_result, *, label: str
) -> None:
    with _open_regular_beneath(
        root_fd, relative, label=label, limit=before.st_size
    ) as (
        _current_fd,
        current,
    ):
        if _stable_identity(current) != _stable_identity(before):
            raise ContractError(f"{label} path changed during verification")


def _read_beneath(
    root_fd: int,
    relative: str,
    *,
    label: str,
    limit: int = MAX_JSON_BYTES,
    budget: _Budget | None = None,
) -> bytes:
    with _open_regular_beneath(root_fd, relative, label=label, limit=limit) as (
        fd,
        before,
    ):
        return _read_open_regular(fd, before, label=label, budget=budget)


def _entry_type_beneath(root_fd: int, relative: str, *, label: str) -> int | None:
    parent_fd, leaf = _open_parent_beneath(root_fd, relative, label=label)
    try:
        try:
            info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ContractError(f"cannot inspect {label}") from exc
        return stat.S_IFMT(info.st_mode)
    finally:
        os.close(parent_fd)


def _sensitive_config_key(key: str) -> bool:
    # npm accepts registry-scoped keys such as
    # //registry.npmjs.org/:_authToken.  Split URL/config punctuation and camel
    # case before matching so alternate scoped spellings cannot hide credentials,
    # while ordinary package metadata such as "author" remains valid.
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    tokens = {
        token for token in re.split(r"[^A-Za-z0-9]+", separated.casefold()) if token
    }
    return bool(tokens & _SENSITIVE_CONFIG_TOKENS)


def _reject_sensitive_fields(value: Any, *, label: str, parent: str = "") -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            package_key = (
                parent
                in {
                    "dependencies",
                    "devDependencies",
                    "optionalDependencies",
                    "peerDependencies",
                    "peerDependenciesMeta",
                }
                and isinstance(key, str)
                and _NPM_NAME.fullmatch(key)
            ) or (
                parent == "packages"
                and isinstance(key, str)
                and key.startswith("node_modules/")
                and all(
                    _NPM_NAME.fullmatch(part) for part in key.split("node_modules/")[1:]
                )
            )
            public_contributor = (
                parent == "contributors"
                and key == "githubUsername"
                and isinstance(nested, str)
            )
            if (
                isinstance(key, str)
                and _sensitive_config_key(key)
                and not package_key
                and not public_contributor
            ):
                raise ContractError(f"sensitive field is forbidden in {label}")
            _reject_sensitive_fields(nested, label=label, parent=key)
    elif isinstance(value, list):
        for nested in value:
            _reject_sensitive_fields(nested, label=label, parent=parent)


def _json_bytes(raw: bytes, *, label: str) -> Any:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ContractError(f"duplicate JSON key in {label}: {key}")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"malformed JSON input: {label}") from exc
    _reject_sensitive_fields(value, label=label)
    return value


def _json_beneath(root_fd: int, relative: str, *, label: str) -> Any:
    return _json_bytes(_read_beneath(root_fd, relative, label=label), label=label)


def _validate_package_name(name: Any, *, label: str) -> str:
    if (
        not isinstance(name, str)
        or len(name.encode("utf-8")) > 214
        or not _NPM_NAME.fullmatch(name)
    ):
        raise ContractError(f"package name is malformed in {label}")
    return name


def _validate_version(version: Any, *, label: str) -> str:
    if not isinstance(version, str) or not _SEMVER.fullmatch(version):
        raise ContractError(f"package version is malformed in {label}")
    return version


def _string_map(value: Any, *, label: str) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(item, str)
        for key, item in value.items()
    ):
        raise ContractError(f"{label} must be a string map")
    return value


def _canonical_install_fields(
    package: Any, *, label: str, include_lock_flags: bool
) -> dict[str, Any]:
    """Return the one reviewed representation of install-affecting npm metadata."""
    if not isinstance(package, dict):
        raise ContractError(f"package metadata is malformed: {label}")
    result: dict[str, Any] = {}
    for field in _PACKAGE_MAP_FIELDS:
        if field not in package:
            continue
        value = package[field]
        if field == "peerDependenciesMeta":
            if not isinstance(value, dict) or any(
                not isinstance(key, str) or not isinstance(item, dict)
                for key, item in value.items()
            ):
                raise ContractError(f"{label} {field} is malformed")
            result[field] = value
        else:
            result[field] = _string_map(value, label=f"{label} {field}")
    for field in _PACKAGE_LIST_FIELDS:
        if field in package:
            value = package[field]
            if not isinstance(value, list) or any(
                not isinstance(item, str) for item in value
            ):
                raise ContractError(f"{label} {field} is malformed")
            result[field] = value
    if "bin" in package:
        value = package["bin"]
        if not isinstance(value, str):
            value = _string_map(value, label=f"{label} bin")
            value = {name: path.removeprefix("./") for name, path in value.items()}
        else:
            value = value.removeprefix("./")
            if isinstance(package.get("name"), str):
                value = {package["name"].rsplit("/", 1)[-1]: value}
        result["bin"] = value
    bundle = package.get("bundleDependencies")
    bundled = package.get("bundledDependencies")
    if bundle is not None and bundled is not None and bundle != bundled:
        raise ContractError(f"{label} bundled dependency aliases disagree")
    if bundle is not None or bundled is not None:
        value = bundle if bundle is not None else bundled
        if isinstance(value, list):
            if any(not isinstance(item, str) for item in value) or len(value) != len(
                set(value)
            ):
                raise ContractError(f"{label} bundleDependencies is malformed")
            value = sorted(value)
        elif not isinstance(value, bool):
            raise ContractError(f"{label} bundleDependencies is malformed")
        result["bundleDependencies"] = value
    if include_lock_flags:
        for field in _PACKAGE_LOCK_FLAGS:
            if field in package:
                if not isinstance(package[field], bool):
                    raise ContractError(f"{label} {field} is malformed")
                result[field] = package[field]
    return result


def _has_install_script(metadata: dict[str, Any]) -> bool:
    scripts = metadata.get("scripts", {})
    return isinstance(scripts, dict) and any(
        name in scripts for name in ("preinstall", "install", "postinstall")
    )


def _package_name_from_path(path: str) -> str:
    safe = _safe_relative(path, label="lock package path")
    parts = PurePosixPath(safe).parts
    positions = [index for index, part in enumerate(parts) if part == "node_modules"]
    if not positions:
        raise ContractError(f"lock package path is malformed: {path}")
    tail = parts[positions[-1] + 1 :]
    if not tail or len(tail) > 2 or (len(tail) == 2) != tail[0].startswith("@"):
        raise ContractError(f"lock package path is malformed: {path}")
    name = "/".join(tail)
    _validate_package_name(name, label=path)
    if tuple(name.split("/")) != tail:
        raise ContractError(f"lock package path is non-canonical: {path}")
    return name


def _tarball_path(name: str, version: str) -> str:
    leaf = name.rsplit("/", 1)[-1]
    return f"/{name}/-/{leaf}-{version}.tgz"


def _reject_npmrc_beneath(root_fd: int, relative: str, *, label: str) -> None:
    start_fd, start_leaf = _open_parent_beneath(root_fd, relative, label=label)
    try:
        try:
            package_fd = os.open(start_leaf, _directory_flags(), dir_fd=start_fd)
        except OSError as exc:
            raise ContractError(f"{label} is not a safe directory") from exc
    finally:
        os.close(start_fd)
    count = 0
    path_bytes = 0

    def visit(directory_fd: int, prefix: str) -> None:
        nonlocal count, path_bytes
        try:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    count += 1
                    path = f"{prefix}/{entry.name}" if prefix else entry.name
                    path_bytes += len(os.fsencode(path))
                    if count > MAX_CACHE_ENTRIES or path_bytes > MAX_TARBALL_PATH_BYTES:
                        raise ContractError(
                            f"{label} tree exceeds its traversal budget"
                        )
                    if entry.name == ".npmrc":
                        raise ContractError(
                            f"package-local .npmrc is forbidden: {path}"
                        )
                    if entry.is_dir(follow_symlinks=False):
                        child_fd = os.open(
                            entry.name, _directory_flags(), dir_fd=directory_fd
                        )
                        try:
                            visit(child_fd, path)
                        finally:
                            os.close(child_fd)
        except OSError as exc:
            raise ContractError(f"cannot safely traverse {label}") from exc

    try:
        visit(package_fd, relative)
    finally:
        os.close(package_fd)


def _safe_relative(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise ContractError(f"{label} is not a safe relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ContractError(f"{label} is not a safe relative path")
    return value


def _read_regular(path: Path, *, limit: int = MAX_JSON_BYTES) -> bytes:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if not hasattr(os, "O_NOFOLLOW"):
        raise ContractError("O_NOFOLLOW is required")
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW)
    except OSError as exc:
        raise ContractError(f"cannot open regular input: {path}") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ContractError(f"input is not a bounded regular file: {path}")
        chunks: list[bytes] = []
        remaining = before.st_size
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise ContractError(f"input ended early: {path}")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise ContractError(f"input grew while reading: {path}")
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ContractError(f"input changed while reading: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _json(path: Path) -> Any:
    return _json_bytes(_read_regular(path), label=str(path))


def _canonical(value: Any) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode()


def load_contract(path: Path) -> dict[str, Any]:
    contract = _json(path)
    if not isinstance(contract, dict) or set(contract) != {
        "schema_version",
        "source_revision",
        "documents",
        "flows",
        "generator",
    }:
        raise ContractError("source contract fields are malformed")
    if contract["schema_version"] != 2 or not _HEX40.fullmatch(
        str(contract["source_revision"])
    ):
        raise ContractError("source contract version or revision is malformed")
    generator = contract["generator"]
    if (
        not isinstance(generator, dict)
        or set(generator) != {"node_version", "npm_version", "registry_origin"}
        or not _SEMVER.fullmatch(str(generator["node_version"]))
        or not _SEMVER.fullmatch(str(generator["npm_version"]))
        or generator["registry_origin"] != REGISTRY_ORIGIN
    ):
        raise ContractError("lock generator identity is malformed")
    documents = contract["documents"]
    if not isinstance(documents, list) or not documents:
        raise ContractError("source contract documents are malformed")
    seen_documents: set[str] = set()
    for item in documents:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ContractError("source document entry is malformed")
        item["path"] = _safe_relative(item["path"], label="document path")
        if item["path"] in seen_documents or not _HEX64.fullmatch(str(item["sha256"])):
            raise ContractError("source document identity is malformed or duplicated")
        seen_documents.add(item["path"])
    flows = contract["flows"]
    if (
        not isinstance(flows, list)
        or any(not isinstance(item, dict) for item in flows)
        or tuple(item.get("id") for item in flows)
        not in (EXPECTED_FLOWS, EXPECTED_FLOWS + FIXTURE_FLOWS)
    ):
        raise ContractError("source contract must list ordered package flows and, optionally, the complete fixture set")
    flow_paths: list[PurePosixPath] = []
    manifest_paths: set[str] = set()
    source_lock_paths: set[str] = set()
    enriched_lock_paths: list[PurePosixPath] = []
    for flow in flows:
        if not isinstance(flow, dict) or set(flow) != {
            "id",
            "path",
            "manifest",
            "source_lock",
            "enriched_lock",
        }:
            raise ContractError("flow entry is malformed")
        flow["path"] = _safe_relative(flow["path"], label="flow path")
        flow["manifest"] = _safe_relative(flow["manifest"], label="flow manifest")
        flow["enriched_lock"] = _safe_relative(
            flow["enriched_lock"], label="enriched lock"
        )
        if flow["source_lock"] is not None:
            flow["source_lock"] = _safe_relative(
                flow["source_lock"], label="source lock"
            )
        flow_path = PurePosixPath(flow["path"])
        if any(
            flow_path == existing
            or flow_path.is_relative_to(existing)
            or existing.is_relative_to(flow_path)
            for existing in flow_paths
        ):
            raise ContractError("flow paths must be unique and non-overlapping")
        flow_paths.append(flow_path)
        expected_manifest = str(flow_path / "package.json")
        if flow["manifest"] != expected_manifest:
            raise ContractError(f"flow manifest path mismatch: {flow['id']}")
        manifest_paths.add(flow["manifest"])
        expected_lock = str(flow_path / "package-lock.json")
        if flow["source_lock"] is not None:
            if flow["source_lock"] != expected_lock:
                raise ContractError(f"flow source lock path mismatch: {flow['id']}")
            source_lock_paths.add(flow["source_lock"])
        enriched_lock = PurePosixPath(flow["enriched_lock"])
        if any(
            enriched_lock == existing
            or enriched_lock.is_relative_to(existing)
            or existing.is_relative_to(enriched_lock)
            for existing in enriched_lock_paths
        ):
            raise ContractError(
                "enriched lock paths must be unique and non-overlapping"
            )
        enriched_lock_paths.append(enriched_lock)
    required_documents = {
        *REQUIRED_CONTROLLER_DOCUMENTS,
        "package.json",
        "package-lock.json",
        *manifest_paths,
        *source_lock_paths,
    }
    if seen_documents != required_documents:
        raise ContractError("source contract document coverage is incomplete or extra")
    return contract


def lock_generation_invocation(
    contract: dict[str, Any],
    *,
    npm: str,
    node_version: str,
    npm_version: str,
    cache: Path,
    user_config: Path,
    global_config: Path,
) -> tuple[list[str], dict[str, str]]:
    """Describe the separately authorized registry lock-generation boundary.

    This networkless auditor never executes the returned command.
    """
    expected = contract["generator"]
    if (
        node_version != expected["node_version"]
        or npm_version != expected["npm_version"]
    ):
        raise ContractError("lock generator runtime identity mismatch")
    command = [
        npm,
        "install",
        "--package-lock-only",
        "--lockfile-version=3",
        "--ignore-scripts",
        f"--cache={cache}",
        f"--registry={expected['registry_origin']}/",
        f"--userconfig={user_config}",
        f"--globalconfig={global_config}",
        "--no-audit",
        "--no-fund",
    ]
    environment = {
        "HOME": str(user_config.parent),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "npm_config_cache": str(cache),
        "npm_config_registry": f"{expected['registry_origin']}/",
        "npm_config_userconfig": str(user_config),
        "npm_config_globalconfig": str(global_config),
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "npm_config_progress": "false",
        "npm_config_update_notifier": "false",
    }
    return command, environment


def _verify_source_fd(contract: dict[str, Any], source_fd: int) -> None:
    for item in contract["documents"]:
        body = _read_beneath(
            source_fd, item["path"], label=f"source document {item['path']}"
        )
        if hashlib.sha256(body).hexdigest() != item["sha256"]:
            raise ContractError(f"pinned source document drift: {item['path']}")
    root_npmrc = _entry_type_beneath(source_fd, ".npmrc", label="root .npmrc")
    if root_npmrc is not None:
        raise ContractError("package-local .npmrc is forbidden: .npmrc")
    for flow in contract["flows"]:
        _json_beneath(
            source_fd,
            flow["manifest"],
            label=f"source manifest {flow['id']}",
        )
        _reject_npmrc_beneath(
            source_fd, flow["path"], label=f"source flow {flow['id']}"
        )
        source_lock = str(PurePosixPath(flow["path"]) / "package-lock.json")
        kind = _entry_type_beneath(
            source_fd, source_lock, label=f"source lock {flow['id']}"
        )
        if flow["source_lock"] is None and kind is not None:
            raise ContractError(f"unexpected source lock appeared: {flow['id']}")
        if flow["source_lock"] is not None and kind != stat.S_IFREG:
            raise ContractError(f"source lock is not regular: {flow['id']}")


def verify_source(contract: dict[str, Any], source: Path) -> None:
    with _directory(source, label="source root") as source_fd:
        _verify_source_fd(contract, source_fd)
        _assert_path_identity(source, source_fd, label="source root")


def _registry_url(
    value: Any, *, label: str, name: str | None = None, version: str | None = None
) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{label} has no exact registry URL")
    parsed = urlsplit(value)
    if (parsed.scheme, parsed.netloc) != (
        "https",
        "registry.npmjs.org",
    ) or not parsed.path:
        raise ContractError(f"{label} is not an exact public-registry artifact")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ContractError(f"{label} registry URL is malformed")
    if (
        name is not None
        and version is not None
        and parsed.path != _tarball_path(name, version)
    ):
        raise ContractError(f"{label} tarball URL does not match name/version")
    return value


def _integrity(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise ContractError(f"{label} has no integrity")
    hashes = []
    for token in value.split():
        match = _SRI.fullmatch(token)
        if not match:
            raise ContractError(f"{label} integrity is malformed")
        try:
            digest = base64.b64decode(match.group(2), validate=True)
        except ValueError as exc:
            raise ContractError(f"{label} integrity is malformed") from exc
        if len(digest) != _HASH[match.group(1)]().digest_size:
            raise ContractError(f"{label} integrity length is malformed")
        hashes.append((_HASH_RANK[match.group(1)], token))
    if not hashes:
        raise ContractError(f"{label} has no integrity")
    return max(hashes)[1]


def _expected_root(
    manifest: dict[str, Any], lock: dict[str, Any], flow_id: str
) -> None:
    packages = lock.get("packages")
    root = packages.get("") if isinstance(packages, dict) else None
    if lock.get("lockfileVersion") != 3 or not isinstance(root, dict):
        raise ContractError(f"enriched lock is not lockfile v3: {flow_id}")
    manifest_fields = _canonical_install_fields(
        manifest, label=f"manifest root {flow_id}", include_lock_flags=False
    )
    root_fields = _canonical_install_fields(
        root, label=f"lock root {flow_id}", include_lock_flags=True
    )
    for field in ("name", "version"):
        expected = manifest.get(field)
        actual = root.get(field)
        if expected != actual:
            raise ContractError(f"enriched lock root drift ({field}): {flow_id}")
    for field in _ROOT_LOCK_FIELDS:
        default = {} if field in _PACKAGE_MAP_FIELDS else None
        if manifest_fields.get(field, default) != root_fields.get(field, default):
            raise ContractError(f"enriched lock root drift ({field}): {flow_id}")
    if root_fields.get("hasInstallScript", False) != _has_install_script(
        manifest_fields
    ):
        raise ContractError(f"enriched lock root drift (hasInstallScript): {flow_id}")


def _local_dependency_manifest(flow_path: str, relative: str) -> str:
    if not re.fullmatch(r"(?:\.\./)+(?:@?[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+", relative):
        raise ContractError(f"unsupported local dependency: file:{relative}")
    parts = list(PurePosixPath(flow_path).parts)
    for component in relative.split("/"):
        if component == "..":
            if not parts:
                raise ContractError("local dependency escapes source root")
            parts.pop()
        else:
            parts.append(component)
    return str(PurePosixPath(*parts) / "package.json")


def _local_lock_targets(contract, source_fd, flow, manifest, lock):
    """Bind npm's sibling package records to hashed source manifests."""
    targets = set()
    links = set()
    pinned = {item["path"] for item in contract["documents"]}
    for field in ("dependencies", "devDependencies", "optionalDependencies"):
        for name, spec in manifest.get(field, {}).items():
            if not spec.startswith("file:"):
                continue
            relative = spec[5:]
            target_manifest = _local_dependency_manifest(flow["path"], relative)
            if target_manifest not in pinned:
                raise ContractError(f"unpinned local dependency: {target_manifest}")
            target = _json_beneath(
                source_fd, target_manifest, label="local dependency manifest"
            )
            if target.get("name") != name:
                raise ContractError(f"local dependency name mismatch: {name}")
            record = lock["packages"].get(relative)
            if not isinstance(record, dict) or any(
                key in record for key in ("resolved", "integrity", "link")
            ):
                raise ContractError(f"invalid local target record: {relative}")
            _expected_root(
                target,
                {"lockfileVersion": 3, "packages": {"": {"name": name, **record}}},
                relative,
            )
            link_path = f"node_modules/{name}"
            if lock["packages"].get(link_path) != {"resolved": relative, "link": True}:
                raise ContractError(f"local dependency link mismatch: {name}")
            targets.add(relative)
            links.add(link_path)
    for path, record in lock["packages"].items():
        if (
            isinstance(record, dict)
            and record.get("link") is True
            and path not in links
        ):
            raise ContractError(f"unbound local dependency link: {path}")
    return targets


def _package_inventory_fds(
    contract: dict[str, Any], source_fd: int, artifacts_fd: int
) -> dict[tuple[str, str], dict[str, Any]]:
    _verify_source_fd(contract, source_fd)
    inventory: dict[tuple[str, str], dict[str, Any]] = {}
    count = 0

    def collect() -> None:
        nonlocal count
        for flow in contract["flows"]:
            manifest = _json_beneath(
                source_fd, flow["manifest"], label=f"manifest {flow['id']}"
            )
            lock = _json_beneath(
                artifacts_fd,
                flow["enriched_lock"],
                label=f"enriched lock {flow['id']}",
            )
            if not isinstance(manifest, dict) or not isinstance(lock, dict):
                raise ContractError(f"package metadata is malformed: {flow['id']}")
            _expected_root(manifest, lock, flow["id"])
            local_targets = _local_lock_targets(
                contract, source_fd, flow, manifest, lock
            )
            for path, package in lock["packages"].items():
                if (
                    not path
                    or path in local_targets
                    or not isinstance(package, dict)
                    or package.get("link") is True
                ):
                    continue
                version_value = package.get("version")
                resolved = package.get("resolved")
                if version_value is None and resolved is None:
                    continue
                version = _validate_version(
                    version_value, label=f"{flow['id']}: {path}"
                )
                derived_name = _package_name_from_path(path)
                name = _validate_package_name(
                    package.get("name", derived_name), label=f"{flow['id']}: {path}"
                )
                if name != derived_name:
                    raise ContractError(
                        f"package name/path mismatch: {flow['id']}: {path}"
                    )
                record = {
                    "name": name,
                    "version": version,
                    "resolved": _registry_url(
                        resolved, label=f"{name}@{version}", name=name, version=version
                    ),
                    "integrity": _integrity(
                        package.get("integrity"), label=f"{name}@{version}"
                    ),
                    **_canonical_install_fields(
                        package, label=f"{flow['id']}: {path}", include_lock_flags=True
                    ),
                }
                key = (name, version)
                # Placement flags describe a dependency edge, not the tarball.
                # Keep them in each reviewed lock and the post-install graph.
                for flag in ("dev", "devOptional", "optional", "peer", "inBundle"):
                    record.pop(flag, None)
                if key in inventory and inventory[key] != record:
                    raise ContractError(
                        f"conflicting package identity: {name}@{version}"
                    )
                inventory[key] = record
                count += 1
                if count > MAX_PACKAGE_VERSIONS:
                    raise ContractError("enriched lock inventory is too large")

    collect()
    if not inventory:
        raise ContractError("enriched locks contain no registry packages")
    return inventory


def package_inventory(
    contract: dict[str, Any], source: Path, artifacts: Path
) -> dict[tuple[str, str], dict[str, Any]]:
    with (
        _directory(source, label="source root") as source_fd,
        _directory(artifacts, label="artifact root") as artifacts_fd,
    ):
        inventory = _package_inventory_fds(contract, source_fd, artifacts_fd)
        _assert_path_identity(source, source_fd, label="source root")
        _assert_path_identity(artifacts, artifacts_fd, label="artifact root")
        return inventory


def alias_for(name: str, version: str) -> str:
    return "dt-" + hashlib.sha256(f"{name}\0{version}".encode()).hexdigest()[:32]


def _alias_documents(
    contract: dict[str, Any], inventory: dict[tuple[str, str], dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    dependencies: dict[str, str] = {}
    packages: dict[str, Any] = {}
    for (name, version), record in sorted(inventory.items()):
        alias = alias_for(name, version)
        if alias in dependencies:
            raise ContractError("npm alias collision")
        dependencies[alias] = f"npm:{name}@{version}"
        packages[f"node_modules/{alias}"] = record
    project_name = f"data-tournaments-js-sdk-cache-{contract['source_revision'][:7]}"
    package = {
        "name": project_name,
        "version": "0.0.0",
        "private": True,
        "dependencies": dependencies,
    }
    packages = {"": package, **packages}
    lock = {
        "name": project_name,
        "version": "0.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": packages,
    }
    return package, lock


def build_alias_project(
    contract: dict[str, Any], source: Path, artifacts: Path, output: Path
) -> None:
    inventory = package_inventory(contract, source, artifacts)
    package, lock = _alias_documents(contract, inventory)
    if output.exists() or output.is_symlink():
        raise ContractError("alias output must not already exist")
    output.parent.mkdir(parents=True, exist_ok=True)
    with _directory(output.parent, label="alias output parent") as parent_fd:
        temporary_name = tempfile.mkdtemp(prefix=".dt-npm-alias-", dir=output.parent)
        temporary = Path(temporary_name)
        try:
            with _directory(temporary, label="temporary alias output") as output_fd:
                for name, body in (
                    ("package.json", _canonical(package)),
                    ("package-lock.json", _canonical(lock)),
                ):
                    fd = os.open(
                        name,
                        os.O_WRONLY
                        | os.O_CREAT
                        | os.O_EXCL
                        | os.O_CLOEXEC
                        | os.O_NOFOLLOW,
                        0o644,
                        dir_fd=output_fd,
                    )
                    try:
                        _write_all(fd, body)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            os.rename(
                temporary.name,
                output.name,
                src_dir_fd=parent_fd,
                dst_dir_fd=parent_fd,
            )
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise


def _content_path(cache: Path, integrity: str) -> Path:
    algorithm, encoded = integrity.split("-", 1)
    digest = base64.b64decode(encoded, validate=True).hex()
    return (
        cache
        / "_cacache"
        / "content-v2"
        / algorithm
        / digest[:2]
        / digest[2:4]
        / digest[4:]
    )


def _content_relative(integrity: str) -> str:
    algorithm, encoded = integrity.split("-", 1)
    digest = base64.b64decode(encoded, validate=True).hex()
    return f"_cacache/content-v2/{algorithm}/{digest[:2]}/{digest[2:4]}/{digest[4:]}"


def _directory_entry_names(
    directory_fd: int, *, label: str, max_entries: int
) -> set[str]:
    names: set[str] = set()
    path_bytes = 0
    try:
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                names.add(entry.name)
                path_bytes += len(os.fsencode(entry.name))
                if len(names) > max_entries or path_bytes > 4096:
                    raise ContractError(f"{label} exceeds its traversal budget")
    except OSError as exc:
        raise ContractError(f"cannot safely enumerate {label}") from exc
    return names


def _verify_cache_root(
    cache_fd: int,
    contract: dict[str, Any],
    inventory: dict[tuple[str, str], dict[str, Any]],
) -> None:
    if _directory_entry_names(cache_fd, label="npm cache root", max_entries=3) != {
        ".fetcher-version",
        "package-lock.json",
        "_cacache",
    }:
        raise ContractError("npm cache root shape is not exact")
    if (
        _read_beneath(
            cache_fd, ".fetcher-version", label="npm fetcher version", limit=16
        )
        != b"2"
    ):
        raise ContractError("npm cache is not fetchNpmDeps version 2")
    _package, expected_lock = _alias_documents(contract, inventory)
    if _read_beneath(
        cache_fd,
        "package-lock.json",
        label="npm cache alias lock",
    ) != _canonical(expected_lock):
        raise ContractError("npm cache alias lock differs from reviewed inventory")
    with _directory_beneath(
        cache_fd, "_cacache", label="npm cacache root"
    ) as cacache_fd:
        if _directory_entry_names(
            cacache_fd, label="npm cacache root", max_entries=2
        ) != {
            "content-v2",
            "index-v5",
        }:
            raise ContractError("npm cacache root shape is not exact")
        for name in ("content-v2", "index-v5"):
            with _directory_beneath(cacache_fd, name, label=f"npm cacache {name}"):
                pass


def _tree_shape_beneath(
    root_fd: int, relative: str, *, label: str
) -> tuple[set[str], set[str]]:
    directories: set[str] = set()
    files: set[str] = set()
    count = 0
    path_bytes = 0

    def visit(directory_fd: int, prefix: str) -> None:
        nonlocal count, path_bytes
        try:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    current = f"{prefix}/{entry.name}" if prefix else entry.name
                    count += 1
                    path_bytes += len(os.fsencode(current))
                    if count > MAX_CACHE_ENTRIES or path_bytes > MAX_TARBALL_PATH_BYTES:
                        raise ContractError(f"{label} exceeds its traversal budget")
                    info = os.stat(
                        entry.name, dir_fd=directory_fd, follow_symlinks=False
                    )
                    if stat.S_ISDIR(info.st_mode):
                        directories.add(current)
                        child_fd = os.open(
                            entry.name, _directory_flags(), dir_fd=directory_fd
                        )
                        try:
                            visit(child_fd, current)
                        finally:
                            os.close(child_fd)
                    elif stat.S_ISREG(info.st_mode):
                        files.add(current)
                    else:
                        raise ContractError(f"{label} contains an unsafe entry")
        except OSError as exc:
            raise ContractError(f"cannot safely enumerate {label}") from exc

    with _directory_beneath(root_fd, relative, label=label) as tree_fd:
        visit(tree_fd, "")
    return directories, files


def _expected_parent_directories(files: set[str]) -> set[str]:
    expected_directories: set[str] = set()
    for relative in files:
        parent = PurePosixPath(relative).parent
        while str(parent) != ".":
            expected_directories.add(str(parent))
            parent = parent.parent
    return expected_directories


def _verify_exact_cache_tree(
    cache_fd: int, relative: str, expected_files: set[str], *, label: str
) -> None:
    actual_directories, actual_files = _tree_shape_beneath(
        cache_fd, relative, label=label
    )
    if (
        actual_files != expected_files
        or actual_directories != _expected_parent_directories(expected_files)
    ):
        raise ContractError(f"{label} differs from exact index references")


def _verify_cache_trees(cache_fd: int, index: dict[str, list[dict[str, Any]]]) -> None:
    content_prefix = "_cacache/content-v2/"
    content_files = {
        _content_relative(entry["integrity"]).removeprefix(content_prefix)
        for entries in index.values()
        for entry in entries
    }
    index_files = {
        entry["_index_relative"] for entries in index.values() for entry in entries
    }
    _verify_exact_cache_tree(
        cache_fd,
        "_cacache/content-v2",
        content_files,
        label="npm cache content tree",
    )
    _verify_exact_cache_tree(
        cache_fd, "_cacache/index-v5", index_files, label="npm cache index tree"
    )


def _cache_index_fd(cache_fd: int) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    count = 0
    index_budget = _Budget("npm cache index", MAX_CACHE_INDEX_BYTES)
    with _directory_beneath(  # noqa: SIM117 - index fd must stay open for traversal
        cache_fd, "_cacache/index-v5", label="npm cache index"
    ) as index_fd:
        with os.scandir(index_fd) as first_entries:
            for first in first_entries:
                if not _INDEX_COMPONENT.fullmatch(first.name) or not first.is_dir(
                    follow_symlinks=False
                ):
                    raise ContractError("npm cache index has a non-canonical level")
                first_fd = os.open(first.name, _directory_flags(), dir_fd=index_fd)
                try:
                    with os.scandir(first_fd) as second_entries:
                        for second in second_entries:
                            if not _INDEX_COMPONENT.fullmatch(
                                second.name
                            ) or not second.is_dir(follow_symlinks=False):
                                raise ContractError(
                                    "npm cache index has a non-canonical level"
                                )
                            second_fd = os.open(
                                second.name, _directory_flags(), dir_fd=first_fd
                            )
                            try:
                                with os.scandir(second_fd) as index_files:
                                    for index_file in index_files:
                                        if not _INDEX_LEAF.fullmatch(
                                            index_file.name
                                        ) or not index_file.is_file(
                                            follow_symlinks=False
                                        ):
                                            raise ContractError(
                                                "npm cache index has a non-canonical leaf"
                                            )
                                        fd = os.open(
                                            index_file.name,
                                            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                                            dir_fd=second_fd,
                                        )
                                        try:
                                            before = os.fstat(fd)
                                            if (
                                                not stat.S_ISREG(before.st_mode)
                                                or before.st_size > MAX_JSON_BYTES
                                            ):
                                                raise ContractError(
                                                    "npm cache index file is not bounded"
                                                )
                                            body = _read_open_regular(
                                                fd,
                                                before,
                                                label="npm cache index file",
                                                budget=index_budget,
                                            )
                                        finally:
                                            os.close(fd)
                                        relative = f"{first.name}/{second.name}/{index_file.name}"
                                        for line in body.splitlines():
                                            checksum, separator, raw = line.partition(
                                                b"\t"
                                            )
                                            if (
                                                not separator
                                                or hashlib.sha1(raw)
                                                .hexdigest()
                                                .encode()
                                                != checksum
                                            ):
                                                raise ContractError(
                                                    "npm cache index checksum is invalid"
                                                )
                                            entry = _json_bytes(
                                                raw, label="npm cache index entry"
                                            )
                                            if (
                                                not isinstance(entry, dict)
                                                or set(entry)
                                                != {
                                                    "key",
                                                    "integrity",
                                                    "time",
                                                    "size",
                                                    "metadata",
                                                }
                                                or not isinstance(entry.get("key"), str)
                                                or not isinstance(
                                                    entry.get("time"), int
                                                )
                                                or entry["time"] < 0
                                            ):
                                                raise ContractError(
                                                    "npm cache index entry is malformed"
                                                )
                                            expected_hash = hashlib.sha256(
                                                entry["key"].encode("utf-8")
                                            ).hexdigest()
                                            expected_relative = (
                                                f"{expected_hash[:2]}/"
                                                f"{expected_hash[2:4]}/"
                                                f"{expected_hash[4:]}"
                                            )
                                            if relative != expected_relative:
                                                raise ContractError(
                                                    "npm cache index entry is misplaced"
                                                )
                                            entry["integrity"] = _integrity(
                                                entry.get("integrity"),
                                                label="cache entry",
                                            )
                                            if not isinstance(
                                                entry.get("size"), int
                                            ) or not (
                                                0 <= entry["size"] <= MAX_TARBALL_BYTES
                                            ):
                                                raise ContractError(
                                                    "npm cache content size is malformed"
                                                )
                                            result[entry["key"]].append(entry)
                                            entry["_index_relative"] = relative
                                            count += 1
                                            if count > MAX_CACHE_ENTRIES:
                                                raise ContractError(
                                                    "npm cache index is too large"
                                                )
                            finally:
                                os.close(second_fd)
                finally:
                    os.close(first_fd)
    return result


def _cache_index(cache: Path) -> dict[str, list[dict[str, Any]]]:
    with _directory(cache, label="npm cache") as cache_fd:
        return _cache_index_fd(cache_fd)


def _verify_cache_content(
    cache_fd: int,
    entry: dict[str, Any],
    *,
    budget: _Budget,
    verified: set[tuple[str, int]],
    retain: bool = False,
    inspect_tarball: dict[str, Any] | None = None,
) -> bytes | dict[str, Any] | None:
    identity = (entry["integrity"], entry["size"])
    if identity in verified and not retain and inspect_tarball is None:
        return None
    relative = _content_relative(entry["integrity"])
    limit = min(MAX_JSON_BYTES, entry["size"]) if retain else MAX_TARBALL_BYTES
    with _open_regular_beneath(
        cache_fd, relative, label="npm cache content", limit=limit
    ) as (fd, before):
        if before.st_size != entry["size"]:
            raise ContractError("npm cache content size mismatch")
        if identity not in verified:
            budget.add(before.st_size)
        algorithm, encoded = entry["integrity"].split("-", 1)
        digest = _HASH[algorithm]()
        chunks: list[bytes] | None = [] if retain else None
        remaining = before.st_size
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise ContractError("npm cache content ended early")
            digest.update(chunk)
            if chunks is not None:
                chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise ContractError("npm cache content grew while reading")
        after = os.fstat(fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ContractError("npm cache content changed while reading")
        if digest.digest() != base64.b64decode(encoded, validate=True):
            raise ContractError("npm cache content integrity mismatch")
        inspected = None
        if inspect_tarball is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            inspected = _inspect_tarball(fd, before, expected=inspect_tarball)
        _assert_regular_identity_beneath(
            cache_fd, relative, before, label="npm cache content"
        )
        verified.add(identity)
        if chunks is not None:
            return b"".join(chunks)
        return inspected


class _BoundedReader(io.RawIOBase):
    """A short-read-safe byte counter around an untrusted compressed stream."""

    def __init__(self, source: Any, *, label: str, limit: int) -> None:
        self._source = source
        self._label = label
        self._limit = limit
        self.consumed = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        # Never forward an unbounded read to gzip or the underlying cache file.
        requested = 1024 * 1024 if size is None or size < 0 else size
        requested = min(requested, self._limit - self.consumed + 1)
        if requested <= 0:
            raise ContractError(f"{self._label} exceeds its byte budget")
        body = self._source.read(requested)
        self.consumed += len(body)
        if self.consumed > self._limit:
            raise ContractError(f"{self._label} exceeds its byte budget")
        return body

    def readinto(self, target: Any) -> int:
        body = self.read(len(target))
        target[: len(body)] = body
        return len(body)


def _drain(reader: _BoundedReader) -> None:
    while reader.read(1024 * 1024):
        pass


def _inspect_tarball(
    fd: int, before: os.stat_result, *, expected: dict[str, Any]
) -> dict[str, Any]:
    name, version = expected["name"], expected["version"]
    expected_fields = _canonical_install_fields(
        expected, label=f"lock {name}@{version}", include_lock_flags=True
    )

    def inspect() -> dict[str, Any]:
        seen: set[str] = set()
        count = 0
        expanded = 0
        path_bytes = 0
        package_json: bytes | None = None
        archive_root: str | None = None
        allowed_roots = {"package"}
        if name.startswith("@types/"):
            basename = name.split("/", 1)[1]
            allowed_roots.add(basename)
            allowed_roots.add(f"{basename} v{'.'.join(version.split('.')[:2])}")
        try:
            with os.fdopen(os.dup(fd), "rb", buffering=0) as raw:
                compressed = _BoundedReader(
                    raw,
                    label=f"tarball compressed stream {name}@{version}",
                    limit=before.st_size,
                )
                decompressor = gzip.GzipFile(fileobj=compressed, mode="rb")
                expanded_limit = min(
                    MAX_TARBALL_EXPANDED_BYTES, max(before.st_size, 1) * 1000
                )
                expanded_stream = _BoundedReader(
                    decompressor,
                    label=f"tarball expanded stream {name}@{version}",
                    limit=expanded_limit,
                )
                archive = (
                    tarfile.open(  # noqa: SIM115 - closed after required EOF drain
                        fileobj=expanded_stream, mode="r|"
                    )
                )
                for member in archive:
                    count += 1
                    path_bytes += len(member.name.encode("utf-8", "surrogateescape"))
                    expanded += max(member.size, 0)
                    if (
                        count > MAX_TARBALL_ENTRIES
                        or path_bytes > MAX_TARBALL_PATH_BYTES
                        or expanded > MAX_TARBALL_EXPANDED_BYTES
                        or expanded > expanded_limit
                    ):
                        raise ContractError(
                            f"tarball exceeds safety budget: {name}@{version}"
                        )
                    path = PurePosixPath(member.name)
                    canonical = "/".join(path.parts)
                    canonical_spelling = (
                        {canonical, canonical + "/"} if member.isdir() else {canonical}
                    )
                    if (
                        not member.name
                        or "\x00" in member.name
                        or "\\" in member.name
                        or path.is_absolute()
                        or any(part in ("", ".", "..") for part in path.parts)
                        or member.name not in canonical_spelling
                        or not path.parts
                        or path.parts[0] not in allowed_roots
                        or (archive_root is not None and path.parts[0] != archive_root)
                        or (len(path.parts) == 1 and not member.isdir())
                        or canonical in seen
                    ):
                        raise ContractError(f"tarball path is unsafe: {name}@{version}")
                    seen.add(canonical)
                    archive_root = path.parts[0]
                    if not (member.isfile() or member.isdir()):
                        raise ContractError(
                            f"tarball member type is unsafe: {name}@{version}"
                        )
                    if member.name == f"{archive_root}/package.json":
                        if not member.isfile() or member.size > 1024 * 1024:
                            raise ContractError(
                                f"tarball package.json is unsafe: {name}@{version}"
                            )
                        extracted = archive.extractfile(member)
                        if extracted is None:
                            raise ContractError(
                                f"tarball package.json is unreadable: {name}@{version}"
                            )
                        package_json = extracted.read(member.size + 1)
                        if len(package_json) != member.size:
                            raise ContractError(
                                f"tarball package.json changed size: {name}@{version}"
                            )
                # Tar stops at its logical end markers.  Continue through the gzip
                # trailer and every concatenated member so hidden expanded bytes and
                # malformed trailing data are still inside the verdict budget.
                _drain(expanded_stream)
                archive.close()
                decompressor.close()
                _drain(compressed)
                if compressed.consumed != before.st_size:
                    raise ContractError(
                        f"tarball compressed stream ended early: {name}@{version}"
                    )
        except (tarfile.TarError, OSError, UnicodeError) as exc:
            raise ContractError(f"tarball is malformed: {name}@{version}") from exc
        if package_json is None:
            raise ContractError(f"tarball lacks package/package.json: {name}@{version}")
        metadata = _json_bytes(package_json, label=f"tarball {name}@{version}")
        if (
            not isinstance(metadata, dict)
            or metadata.get("name") != name
            or metadata.get("version") != version
        ):
            raise ContractError(f"tarball identity mismatch: {name}@{version}")
        tar_fields = _canonical_install_fields(
            metadata, label=f"tarball {name}@{version}", include_lock_flags=False
        )
        for field, value in expected_fields.items():
            if field in _PACKAGE_LOCK_FLAGS:
                continue
            if tar_fields.get(field) != value:
                raise ContractError(f"tarball identity mismatch: {name}@{version}")
        if _has_install_script(tar_fields) and not expected_fields.get(
            "hasInstallScript", False
        ):
            raise ContractError(f"tarball install-script drift: {name}@{version}")
        return tar_fields

    return inspect()


def _packument_install_fields_match(packument_fields, tar_fields):
    def normalized_fields(fields):
        result = dict(fields)
        # npm registry metadata can repeat optional dependencies in dependencies.
        dependencies = {
            key: value
            for key, value in fields.get("dependencies", {}).items()
            if key not in fields.get("optionalDependencies", {})
        }
        if dependencies:
            result["dependencies"] = dependencies
        else:
            result.pop("dependencies", None)
        if "scripts" in result:
            result["scripts"] = {
                key: re.sub(
                    r"^\./node_modules/\.bin/(?=[A-Za-z0-9_-]+(?:\s|$))", "", value
                )
                for key, value in result["scripts"].items()
            }
        return result

    packument_fields = normalized_fields(packument_fields)
    tar_fields = normalized_fields(tar_fields)
    if packument_fields == tar_fields:
        return True
    # npm publication may add its default node-gyp command to registry metadata.
    # Rebuild reloads the installed manifest before deciding which scripts run.
    registry_scripts = packument_fields.get("scripts", {})
    archive_scripts = tar_fields.get("scripts", {})
    if registry_scripts.get("install") != "node-gyp rebuild" or any(
        event in archive_scripts for event in ("install", "preinstall")
    ):
        return False
    normalized = dict(packument_fields)
    normalized["scripts"] = {
        key: value for key, value in registry_scripts.items() if key != "install"
    }
    if "scripts" not in tar_fields and not normalized["scripts"]:
        normalized.pop("scripts")
    return normalized == tar_fields


def packument_url(name: str) -> str:
    _validate_package_name(name, label="packument")
    return f"{REGISTRY_ORIGIN}/{name.replace('/', '%2f')}"


def _audit_cache_fds(
    contract: dict[str, Any], source_fd: int, artifacts_fd: int, cache_fd: int
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    inventory = _package_inventory_fds(contract, source_fd, artifacts_fd)
    _verify_cache_root(cache_fd, contract, inventory)
    index = _cache_index_fd(cache_fd)
    _verify_cache_trees(cache_fd, index)
    expected_keys = {
        f"make-fetch-happen:request-cache:{package['resolved']}"
        for package in inventory.values()
    } | {
        f"make-fetch-happen:request-cache:{packument_url(name)}"
        for name, _version in inventory
    }
    if set(index) != expected_keys:
        raise ContractError("npm cache index contains missing or extra request keys")
    content_budget = _Budget("npm cache content", MAX_CACHE_CONTENT_BYTES)
    verified: set[tuple[str, int]] = set()
    versions: dict[str, set[str]] = defaultdict(set)
    expected_by_name: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    tar_fields: dict[tuple[str, str], dict[str, Any]] = {}

    def inspect_contents() -> None:
        for (name, version), package in inventory.items():
            versions[name].add(version)
            expected_by_name[name][version] = package
            key = f"make-fetch-happen:request-cache:{package['resolved']}"
            entries = index.get(key, [])
            if len(entries) != 1 or entries[0]["integrity"] != package["integrity"]:
                raise ContractError(f"npm cache lacks exact tarball: {name}@{version}")
            entry = entries[0]
            metadata = entry.get("metadata")
            if (
                not isinstance(metadata, dict)
                or set(metadata) != {"url", "options"}
                or metadata.get("options") != {"compress": True}
                or metadata.get("url") != package["resolved"]
                or "reqHeaders" in metadata
            ):
                raise ContractError(
                    f"npm tarball cache metadata is malformed: {name}@{version}"
                )
            inspected = _verify_cache_content(
                cache_fd,
                entry,
                budget=content_budget,
                verified=verified,
                inspect_tarball=package,
            )
            assert isinstance(inspected, dict)
            tar_fields[(name, version)] = inspected

        for name, requested in versions.items():
            key = f"make-fetch-happen:request-cache:{packument_url(name)}"
            entries = index.get(key, [])
            if len(entries) != 2:
                raise ContractError(
                    f"npm cache must contain exactly two packuments: {name}"
                )
            accepts: set[str] = set()
            contents: list[bytes] = []
            expected_url = packument_url(name)
            for entry in entries:
                metadata = entry.get("metadata")
                headers = (
                    metadata.get("reqHeaders") if isinstance(metadata, dict) else None
                )
                if (
                    not isinstance(metadata, dict)
                    or set(metadata) != {"url", "options", "reqHeaders"}
                    or metadata.get("options") != {"compress": True}
                    or not isinstance(headers, dict)
                    or set(headers) != {"accept"}
                    or headers.get("accept") not in {CORGI_ACCEPT, FULL_ACCEPT}
                    or entry.get("key") != key
                    or metadata.get("url") != expected_url
                ):
                    raise ContractError(
                        f"npm packument cache metadata is malformed: {name}"
                    )
                accepts.add(headers["accept"])
                content = _verify_cache_content(
                    cache_fd,
                    entry,
                    budget=content_budget,
                    verified=verified,
                    retain=True,
                )
                assert content is not None
                contents.append(content)
            if accepts != {CORGI_ACCEPT, FULL_ACCEPT}:
                raise ContractError(f"npm cache lacks both packuments: {name}")
            if contents[0] != contents[1]:
                raise ContractError(f"npm packument variants disagree: {name}")
            body = _json_bytes(contents[0], label=f"npm packument {name}")
            body_versions = body.get("versions") if isinstance(body, dict) else None
            if (
                not isinstance(body, dict)
                or body.get("name") != name
                or not isinstance(body_versions, dict)
                or set(body_versions) != requested
            ):
                raise ContractError(f"npm packument lacks exact versions: {name}")
            for version, expected in expected_by_name[name].items():
                version_record = body_versions.get(version)
                if (
                    not isinstance(version_record, dict)
                    or version_record.get("name") != name
                    or version_record.get("version") != version
                    or not isinstance(version_record.get("dist"), dict)
                    or version_record["dist"].get("tarball") != expected["resolved"]
                    or _integrity(
                        version_record["dist"].get("integrity"),
                        label=f"packument {name}@{version}",
                    )
                    != expected["integrity"]
                ):
                    raise ContractError(f"npm packument dist drift: {name}@{version}")
                packument_fields = _canonical_install_fields(
                    version_record,
                    label=f"packument {name}@{version}",
                    include_lock_flags=False,
                )
                if not _packument_install_fields_match(
                    packument_fields, tar_fields[(name, version)]
                ):
                    raise ContractError(
                        f"npm packument metadata drift: {name}@{version}"
                    )

    inspect_contents()
    return inventory, index


def audit_cache(
    contract: dict[str, Any], source: Path, artifacts: Path, cache: Path
) -> None:
    with (
        _directory(source, label="source root") as source_fd,
        _directory(artifacts, label="artifact root") as artifacts_fd,
        _directory(cache, label="npm cache") as cache_fd,
    ):
        _audit_cache_fds(contract, source_fd, artifacts_fd, cache_fd)
        _assert_path_identity(source, source_fd, label="source root")
        _assert_path_identity(artifacts, artifacts_fd, label="artifact root")
        _assert_path_identity(cache, cache_fd, label="npm cache root")


_LOCK_FIELDS = (
    "name",
    "version",
    "resolved",
    "integrity",
    "link",
    *_PACKAGE_MAP_FIELDS,
    *_PACKAGE_LIST_FIELDS,
    "bundleDependencies",
    "bin",
    *_PACKAGE_LOCK_FLAGS,
)


def _normalized_lock_graph(lock: Any, *, label: str) -> dict[str, Any]:
    packages = lock.get("packages") if isinstance(lock, dict) else None
    if not isinstance(packages, dict) or lock.get("lockfileVersion") not in (2, 3):
        raise ContractError(f"post-install lock is malformed: {label}")
    result: dict[str, Any] = {}
    for path, package in packages.items():
        if not isinstance(path, str) or not isinstance(package, dict):
            raise ContractError(f"post-install lock package is malformed: {label}")
        if path and not re.fullmatch(r"(?:\.\./)+(?:@?[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+", path):
            _safe_relative(path, label=f"post-install package path {label}")
        identity = {
            field: package[field]
            for field in _LOCK_FIELDS
            if field in package
            if field
            not in {
                *_PACKAGE_MAP_FIELDS,
                *_PACKAGE_LIST_FIELDS,
                "bundleDependencies",
                "bin",
                *_PACKAGE_LOCK_FLAGS,
            }
        }
        result[path] = {
            **identity,
            **_canonical_install_fields(
                package,
                label=f"post-install package {label}: {path}",
                include_lock_flags=True,
            ),
        }
    return result


def _retain_legacy_dist_omissions(actual, expected, source_lock):
    """npm preserves missing dist fields in existing v2 locks after install."""
    source_packages = source_lock.get("packages", {})
    for path, record in actual.items():
        original = source_packages.get(path, {})
        reviewed = expected.get(path, {})
        if (
            not path
            or not original
            or original.get("version") != reviewed.get("version")
        ):
            continue
        for field in ("resolved", "integrity"):
            if field not in original and field not in record:
                reviewed.pop(field, None)


def _write_all(fd: int, body: bytes) -> None:
    view = memoryview(body)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise ContractError("short write while materializing npm cache")
        view = view[written:]


def _copy_cache_content(
    source_fd: int,
    destination: Path,
    integrity: str,
    *,
    expected_size: int,
    budget: _Budget,
) -> None:
    relative = _content_relative(integrity)
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    with _open_regular_beneath(
        source_fd, relative, label="npm cache copy source", limit=MAX_TARBALL_BYTES
    ) as (input_fd, before):
        if before.st_size != expected_size:
            raise ContractError("npm cache changed before private copy")
        budget.add(before.st_size)
        output_fd = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
        try:
            remaining = before.st_size
            while remaining:
                chunk = os.read(input_fd, min(1024 * 1024, remaining))
                if not chunk:
                    raise ContractError("npm cache ended during private copy")
                _write_all(output_fd, chunk)
                remaining -= len(chunk)
            if os.read(input_fd, 1):
                raise ContractError("npm cache grew during private copy")
        finally:
            os.close(output_fd)
        after = os.fstat(input_fd)
        if (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
        ) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise ContractError("npm cache changed during private copy")


def _materialize_private_cache_fd(
    cache_fd: int, index: dict[str, list[dict[str, Any]]], destination: Path
) -> None:
    destination.mkdir(mode=0o700)
    root_files = {
        ".fetcher-version": 16,
        "package-lock.json": MAX_JSON_BYTES,
    }
    copied: set[tuple[str, int]] = set()
    budget = _Budget("private npm cache copy", MAX_CACHE_CONTENT_BYTES)
    entries_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entries in index.values():
        for entry in entries:
            entries_by_file[entry["_index_relative"]].append(entry)

    def copy_contents() -> None:
        for name, limit in root_files.items():
            body = _read_beneath(cache_fd, name, label=f"npm cache {name}", limit=limit)
            output_fd = os.open(
                destination / name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
            try:
                _write_all(output_fd, body)
            finally:
                os.close(output_fd)
        for relative, entries in entries_by_file.items():
            target = destination / "_cacache" / "index-v5" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            lines: list[bytes] = []
            for entry in entries:
                public = {
                    key: value
                    for key, value in entry.items()
                    if not key.startswith("_")
                }
                raw = json.dumps(public, sort_keys=True, separators=(",", ":")).encode()
                lines.append(hashlib.sha1(raw).hexdigest().encode() + b"\t" + raw)
            target.write_bytes(b"\n".join(lines))
            for entry in entries:
                identity = (entry["integrity"], entry["size"])
                if identity not in copied:
                    _copy_cache_content(
                        cache_fd,
                        destination,
                        entry["integrity"],
                        expected_size=entry["size"],
                        budget=budget,
                    )
                    copied.add(identity)

    copy_contents()


def _run_install(
    command: list[str], *, cwd: Path, env: dict[str, str]
) -> tuple[int, bytes]:
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    assert process.stdout is not None
    tail = bytearray()
    total = 0
    deadline = time.monotonic() + 600
    forced_status = None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    forced_status = 124
                    break
                if not selector.select(timeout=min(remaining, 1)):
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                total += len(chunk)
                tail.extend(chunk)
                del tail[:-INSTALL_LOG_TAIL_BYTES]
                if total > MAX_INSTALL_LOG_BYTES:
                    forced_status = 75
                    break
        if forced_status is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        return forced_status if forced_status is not None else returncode, bytes(tail)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()
        process.wait(timeout=10)


def verify_installs(
    contract: dict[str, Any],
    source: Path,
    artifacts: Path,
    cache: Path,
    *,
    npm: str = "npm",
) -> None:
    """Run the five ordinary package installs offline in independent clean copies."""
    with (
        _directory(source, label="source root") as source_fd,
        _directory(artifacts, label="artifact root") as artifacts_fd,
        _directory(cache, label="npm cache") as cache_fd,
        tempfile.TemporaryDirectory(prefix="dt-npm-five-flow-") as raw_tmp,
    ):
        _inventory, index = _audit_cache_fds(
            contract, source_fd, artifacts_fd, cache_fd
        )
        temporary = Path(raw_tmp)
        home = temporary / "home"
        home.mkdir(mode=0o700)
        user_config = temporary / "user.npmrc"
        global_config = temporary / "global.npmrc"
        for config in (user_config, global_config):
            fd = os.open(
                config,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
            os.close(fd)
        private_cache = temporary / "cache"
        _materialize_private_cache_fd(cache_fd, index, private_cache)
        with _directory(private_cache, label="private npm cache") as private_cache_fd:
            _audit_cache_fds(contract, source_fd, artifacts_fd, private_cache_fd)
        held_source = Path(f"/proc/self/fd/{source_fd}")
        for flow in contract["flows"]:
            source_copy = temporary / flow["id"]
            shutil.copytree(held_source, source_copy, symlinks=True)
            for directory, _subdirs, files in os.walk(source_copy, followlinks=False):
                Path(directory).chmod(Path(directory).stat().st_mode | stat.S_IWUSR)
                for filename in files:
                    copied = Path(directory) / filename
                    if not copied.is_symlink():
                        copied.chmod(copied.stat().st_mode | stat.S_IWUSR)
            work = source_copy / flow["path"]
            lock = work / "package-lock.json"
            if flow["source_lock"] is None and (lock.exists() or lock.is_symlink()):
                raise ContractError(f"lockless source copy gained a lock: {flow['id']}")
            environment = {
                "HOME": str(home),
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PATH": os.environ.get("PATH", ""),
                "CI": "1",
                "NO_PROXY": "*",
                "no_proxy": "*",
                "HTTP_PROXY": "",
                "HTTPS_PROXY": "",
                "ALL_PROXY": "",
                "http_proxy": "",
                "https_proxy": "",
                "all_proxy": "",
                "npm_config_cache": str(private_cache),
                "npm_config_registry": f"{REGISTRY_ORIGIN}/",
                "npm_config_userconfig": str(user_config),
                "npm_config_globalconfig": str(global_config),
                "npm_config_offline": "true",
                "npm_config_audit": "false",
                "npm_config_fund": "false",
                "npm_config_progress": "false",
                "npm_config_update_notifier": "false",
            }
            command = [
                npm,
                "install",
                "--offline",
                "--ignore-scripts",
                f"--cache={private_cache}",
                f"--registry={REGISTRY_ORIGIN}/",
                f"--userconfig={user_config}",
                f"--globalconfig={global_config}",
                "--no-audit",
                "--no-fund",
            ]
            returncode, tail = _run_install(command, cwd=work, env=environment)
            if returncode != 0:
                rendered = tail.decode("utf-8", "replace")
                raise ContractError(
                    f"offline npm flow failed ({flow['id']}):\n{rendered}"
                )
            actual_lock = _json(work / "package-lock.json")
            expected_lock = _json_beneath(
                artifacts_fd,
                flow["enriched_lock"],
                label=f"enriched lock {flow['id']}",
            )
            actual_graph = _normalized_lock_graph(
                actual_lock, label=f"actual {flow['id']}"
            )
            expected_graph = _normalized_lock_graph(
                expected_lock, label=f"expected {flow['id']}"
            )
            if flow["source_lock"] is not None:
                source_lock = _json_beneath(
                    source_fd, flow["source_lock"], label=f"source lock {flow['id']}"
                )
                _retain_legacy_dist_omissions(actual_graph, expected_graph, source_lock)
            if actual_graph != expected_graph:
                differences = {
                    path: sorted(
                        key
                        for key in actual_graph.get(path, {}).keys()
                        | expected_graph.get(path, {}).keys()
                        if actual_graph.get(path, {}).get(key)
                        != expected_graph.get(path, {}).get(key)
                    )
                    for path in actual_graph.keys() | expected_graph.keys()
                    if actual_graph.get(path) != expected_graph.get(path)
                }
                raise ContractError(
                    f"offline install lock graph drift: {flow['id']}: {json.dumps(differences, sort_keys=True)[:8000]}"
                )
        _audit_cache_fds(contract, source_fd, artifacts_fd, cache_fd)
        _assert_path_identity(source, source_fd, label="source root")
        _assert_path_identity(artifacts, artifacts_fd, label="artifact root")
        _assert_path_identity(cache, cache_fd, label="npm cache root")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("verify-source", "build-alias", "audit-cache", "verify-installs"),
    )
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--npm", default="npm")
    args = parser.parse_args(argv)
    contract = load_contract(args.contract)
    if args.command == "verify-source":
        verify_source(contract, args.source)
    elif args.command == "build-alias":
        if args.artifacts is None or args.output is None:
            parser.error("build-alias requires --artifacts and --output")
        build_alias_project(contract, args.source, args.artifacts, args.output)
    elif args.command == "audit-cache":
        if args.artifacts is None or args.cache is None:
            parser.error("audit-cache requires --artifacts and --cache")
        audit_cache(contract, args.source, args.artifacts, args.cache)
    else:
        if args.artifacts is None or args.cache is None:
            parser.error("verify-installs requires --artifacts and --cache")
        verify_installs(contract, args.source, args.artifacts, args.cache, npm=args.npm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
