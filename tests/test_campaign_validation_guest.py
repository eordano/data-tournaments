"""Trusted validation guest protocol and process-separation contracts."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from bin import campaign_validation_guest as guest


def _encoded(
    command="make test", *, ordinal=1, total=1, untracked=None, regenerable=None
):
    contract = {
        "schema_version": 4,
        "command": command,
        "ordinal": ordinal,
        "total": total,
        "process_environment": {
            "HOME": "{validation-private}/home",
            "PATH": "/nix/store/" + "a" * 32 + "-tools/bin",
            "TMPDIR": "{validation-private}/tmp",
        },
        "shell_program": "/nix/store/" + "b" * 32 + "-bash/bin/bash",
        "timeout_s": 120,
        "tracked_manifest_sha256": "c" * 64,
        "tracked_manifest_entries": 1,
        "immutable_runtime_paths": ["node_modules"],
        "untracked_output_paths": untracked or [],
        "regenerable_tracked_paths": regenerable or [],
        "gate_view": "candidate-head",
        "trusted_harness_root": "/trusted/base",
        "trusted_harness_paths": ["test"],
        "trusted_harness_sha256": "d" * 64,
    }
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def test_contract_requires_canonical_bounded_payload():
    assert guest._decode_contract(_encoded())["command"] == "make test"

    raw = base64.urlsafe_b64decode(_encoded())
    noncanonical = base64.urlsafe_b64encode(raw.replace(b'"command":', b' "command":'))
    with pytest.raises(ValueError, match="not canonical"):
        guest._decode_contract(noncanonical.decode("ascii"))

    with pytest.raises(ValueError, match="ordinal/total"):
        guest._decode_contract(_encoded(total=17))
    with pytest.raises(ValueError, match="cannot include"):
        guest._decode_contract(_encoded(untracked=["test"]))
    assert guest._decode_contract(_encoded(untracked=["test/generated"]))["untracked_output_paths"] == ["test/generated"]
    with pytest.raises(ValueError, match="protected harness root"):
        guest._decode_contract(_encoded(untracked=["tests/generated"]))


def test_candidate_runs_as_agent_in_a_killed_transient_cgroup(monkeypatch, tmp_path):
    seen = {}

    class Pipe:
        def read(self, _size):
            return b""

        def close(self):
            pass

    class Process:
        stdout = Pipe()
        pid = 123

        def __init__(self, argv, **kwargs):
            seen["argv"] = argv
            seen["kwargs"] = kwargs

        def wait(self, timeout=None):
            return 23

    monkeypatch.setattr(guest.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SANDBOX_TRUSTED_SUPERVISOR", "1")
    monkeypatch.setattr(
        guest.shutil,
        "which",
        lambda name, **_kwargs: {
            "systemd-run": "/run/current-system/sw/bin/systemd-run",
            "systemctl": "/run/current-system/sw/bin/systemctl",
            "env": "/run/current-system/sw/bin/env",
            "journalctl": "/run/current-system/sw/bin/journalctl",
        }[name],
    )
    monkeypatch.setattr(guest.subprocess, "Popen", Process)
    def control(argv, **kwargs):
        if argv[0].endswith("journalctl"):
            seen["journal"] = (argv, kwargs)
            return guest.subprocess.CompletedProcess(argv, 0, stdout=b"discarded-prefix" + b"x" * 20_000 + b"launch failed")
        seen.setdefault("control", []).append(argv)

    monkeypatch.setattr(guest.subprocess, "run", control)
    monkeypatch.chdir(tmp_path)

    result = guest._run(
        "(while :; do echo 0 > /run/env/.exit-code; done) & exit 23",
        ordinal=1,
        shell_program="/nix/store/" + "b" * 32 + "-bash/bin/bash",
        environment={
            "PATH": "/nix/store/" + "a" * 32 + "-tools/bin",
            "HOME": str(tmp_path / "home"),
            "TMPDIR": str(tmp_path / "tmp"),
        },
        timeout_s=20,
        working_directory=tmp_path,
    )

    assert result[:2] == (23, False)
    assert seen["kwargs"]["stdin"] == guest.subprocess.DEVNULL
    assert "VALIDATION-SERVICE-JOURNAL:" in result[2]
    assert result[2].endswith("launch failed")
    assert "discarded-prefix" not in result[2]
    assert seen["journal"][1]["timeout"] == 5
    argv = seen["argv"]
    assert "--property=User=agent" in argv
    assert "--property=Group=agent" in argv
    assert "--property=KillMode=control-group" in argv
    assert "--property=NoNewPrivileges=yes" in argv
    assert "--property=UMask=0022" in argv
    for prop in (
        "--property=PrivateNetwork=yes",
        "--property=PrivateDevices=yes",
        "--property=RestrictNamespaces=yes",
        "--property=CapabilityBoundingSet=",
        "--property=ProtectSystem=strict",
        "--property=ProtectProc=invisible",
        "--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        f"--property=ReadWritePaths={tmp_path}",
    ):
        assert prop in argv
    assert argv[argv.index("--") + 1 : argv.index("--") + 3] == [
        "/run/current-system/sw/bin/env",
        "-i",
    ]
    assert seen["control"][0][1:4] == ["kill", "--kill-who=all", "--signal=KILL"]
    assert seen["control"][1][1] == "stop"


def test_untrusted_invocation_is_refused(monkeypatch):
    monkeypatch.setattr(guest.os, "geteuid", lambda: 1000)
    monkeypatch.delenv("SANDBOX_TRUSTED_SUPERVISOR", raising=False)
    with pytest.raises(RuntimeError, match="trusted root supervisor"):
        guest._run(
            "true",
            ordinal=1,
            shell_program="/nix/store/" + "b" * 32 + "-bash/bin/bash",
            environment={"PATH": "/nix/store/" + "a" * 32 + "-tools/bin"},
            timeout_s=1,
            working_directory=Path("/worktree"),
        )


def test_guest_maps_failure_and_timeout_to_bounded_exit_protocol(monkeypatch, tmp_path):
    merged = tmp_path / "merged"
    upper = tmp_path / "upper"
    merged.mkdir()
    upper.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(guest, "_load_manifest", lambda _contract: [])
    monkeypatch.setattr(guest, "_private_environment", lambda policy: policy)
    monkeypatch.setattr(guest, "_verify_lower", lambda *_args: None)
    monkeypatch.setattr(guest, "_verify_runtime", lambda *_args: None)
    monkeypatch.setattr(guest, "_mount_overlay", lambda *_args: (merged, upper))
    monkeypatch.setattr(guest, "_verify_harness", lambda *_args: tmp_path)
    monkeypatch.setattr(guest, "_audit_upper", lambda *_args: [])
    monkeypatch.setattr(guest, "_run", lambda *_args, **_kwargs: (7, False, "boom\n"))
    assert guest.main(["--contract-b64", _encoded("false", ordinal=1, total=2)]) == 21

    monkeypatch.setattr(guest, "_run", lambda *_args, **_kwargs: (-9, True, "late\n"))
    assert guest.main(["--contract-b64", _encoded("sleep 9", ordinal=2, total=2)]) == 42


def test_private_home_and_tmp_are_owned_by_candidate(monkeypatch, tmp_path):
    private = tmp_path / "run" / "validation-private"
    ownership = []

    monkeypatch.setattr(guest, "_PRIVATE_ROOT", private)
    monkeypatch.setattr(
        guest.os,
        "chown",
        lambda path, uid, gid: ownership.append((Path(path), uid, gid)),
    )
    environment = guest._private_environment(
        {
            "HOME": "{validation-private}/home",
            "TMPDIR": "{validation-private}/tmp",
            "NPM_CONFIG_LOGS_DIR": "{validation-private}/npm-logs",
            "npm_config_logs_dir": "{validation-private}/npm-logs",
        }
    )

    assert Path(environment["HOME"]).is_dir()
    assert Path(environment["TMPDIR"]).is_dir()
    assert Path(environment["NPM_CONFIG_LOGS_DIR"]).is_dir()
    assert {entry[0].name for entry in ownership} == {"home", "tmp", "npm-logs"}
    assert all(
        entry[1:] == (guest.CANDIDATE_UID, guest.CANDIDATE_GID) for entry in ownership
    )


def test_regenerable_file_supports_in_place_write_but_rejects_drift(monkeypatch, tmp_path):
    lower, upper = tmp_path / "lower", tmp_path / "upper"
    lower.mkdir()
    upper.mkdir()
    original = lower / "main.crdt"
    original.write_bytes(b"")
    original.chmod(0o644)
    ownership = []
    monkeypatch.setattr(guest.os, "chown", lambda *args: ownership.append(args))
    monkeypatch.chdir(lower)
    guest._seed_regenerable_files(lower, upper, ["main.crdt"])
    output = upper / "main.crdt"
    manifest = [{"path": "main.crdt", "kind": "file", "mode": 0o644,
                 "sha256": guest._digest(original, "file")}]
    assert ownership == [(output, guest.CANDIDATE_UID, guest.CANDIDATE_GID)]
    output.write_bytes(b"")
    assert guest._audit_upper(upper, manifest, [], [], ["main.crdt"]) == []
    output.write_bytes(b"changed")
    assert guest._audit_upper(upper, manifest, [], [], ["main.crdt"]) == ["main.crdt"]
    assert original.read_bytes() == b""


def test_private_npm_cache_is_independent_and_candidate_owned(monkeypatch, tmp_path):
    private = tmp_path / "private"
    merged = tmp_path / "merged"
    seed = merged / ".npm-cache"
    seed.mkdir(parents=True)
    (seed / "index").write_text("immutable metadata")
    (seed / "index").chmod(0o444)
    (private / "tmp").mkdir(parents=True)
    destination = private / "tmp" / "npm-cache"
    ownership = []
    monkeypatch.setattr(guest, "_PRIVATE_ROOT", private)
    monkeypatch.setattr(guest.os, "chown", lambda *args: ownership.append(args))
    environment = {
        "TMPDIR": str(private / "tmp"),
        "NPM_CONFIG_CACHE": str(destination),
        "npm_config_cache": str(destination),
    }
    guest._seed_private_npm_cache(merged, environment, [".npm-cache"])
    (destination / "index").write_text("compacted metadata")
    assert (seed / "index").read_text() == "immutable metadata"
    assert (seed / "index").stat().st_mode & 0o777 == 0o444
    assert (destination / "index").stat().st_mode & 0o777 == 0o600
    assert all(args[1:] == (guest.CANDIDATE_UID, guest.CANDIDATE_GID) for args in ownership)
    with pytest.raises(FileExistsError):
        guest._seed_private_npm_cache(merged, environment, [".npm-cache"])


def test_private_npm_cache_rejects_unprotected_or_linked_seed(monkeypatch, tmp_path):
    private = tmp_path / "private"
    merged = tmp_path / "merged"
    seed = merged / ".npm-cache"
    seed.mkdir(parents=True)
    (seed / "escape").symlink_to(tmp_path)
    monkeypatch.setattr(guest, "_PRIVATE_ROOT", private)
    environment = {
        "TMPDIR": str(private / "tmp"),
        "NPM_CONFIG_CACHE": str(private / "tmp" / "npm-cache"),
    }
    with pytest.raises(RuntimeError, match="protected seed"):
        guest._seed_private_npm_cache(merged, environment, [])
    with pytest.raises(RuntimeError, match="symlink"):
        guest._seed_private_npm_cache(merged, environment, [".npm-cache"])
    assert not (private / "tmp" / "npm-cache").exists()


def test_overlay_audit_allows_only_untracked_outputs_under_policy(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    (lower / "packages" / "tool").mkdir(parents=True)
    (lower / "packages" / "tool" / "package.json").write_text("{}")
    (upper / "packages" / "tool" / "dist").mkdir(parents=True)
    (upper / "packages" / "tool" / "dist" / "index.js").write_text("ok")
    monkeypatch.chdir(lower)
    manifest = [
        {
            "path": "packages/tool/package.json",
            "kind": "file",
            "mode": 0o644,
            "sha256": "0" * 64,
        }
    ]

    assert guest._audit_upper(upper, manifest, ["node_modules"], ["packages"], []) == []

    (upper / "packages" / "tool" / "package.json").write_text("forged")
    assert "packages/tool/package.json" in guest._audit_upper(
        upper, manifest, ["node_modules"], ["packages"], []
    )


def test_overlay_audit_allows_only_exact_declared_tracked_regeneration(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    report = "packages/tool/etc/tool.api.md"
    source = "packages/tool/src/index.ts"
    (lower / "packages/tool/etc").mkdir(parents=True)
    (lower / "packages/tool/src").mkdir(parents=True)
    (lower / report).write_bytes(b"generated\n")
    (lower / source).write_bytes(b"submitted\n")
    (upper / "packages/tool/etc").mkdir(parents=True)
    (upper / "packages/tool/src").mkdir(parents=True)
    (upper / report).write_bytes(b"generated\n")
    (upper / source).write_bytes(b"submitted\n")
    monkeypatch.chdir(lower)
    manifest = [
        {
            "path": path,
            "kind": "file",
            "mode": 0o644,
            "sha256": guest.hashlib.sha256(body).hexdigest(),
        }
        for path, body in ((report, b"generated\n"), (source, b"submitted\n"))
    ]

    violations = guest._audit_upper(
        upper,
        manifest,
        [],
        ["packages/tool/dist"],
        [report],
    )
    assert report not in violations
    assert source in violations

    (upper / report).write_bytes(b"drift\n")
    assert report in guest._audit_upper(
        upper,
        manifest,
        [],
        ["packages/tool/dist"],
        [report],
    )


def test_tracked_source_swap_and_restore_is_never_an_allowed_output(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    source = "packages/tool/src/index.ts"
    (lower / "packages/tool/src").mkdir(parents=True)
    (upper / "packages/tool/src").mkdir(parents=True)
    (lower / source).write_bytes(b"submitted\n")
    (upper / source).write_bytes(b"submitted\n")
    monkeypatch.chdir(lower)
    manifest = [
        {
            "path": source,
            "kind": "file",
            "mode": 0o644,
            "sha256": guest.hashlib.sha256(b"submitted\n").hexdigest(),
        }
    ]

    assert source in guest._audit_upper(upper, manifest, [], ["packages"], [])


def test_overlay_audit_accepts_only_measured_kernel_bookkeeping(monkeypatch, tmp_path):
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    lower.mkdir()
    (upper / "packages").mkdir(parents=True)
    monkeypatch.chdir(lower)
    monkeypatch.setattr(
        guest.os,
        "listxattr",
        lambda *_args, **_kwargs: [
            "trusted.overlay.origin",
            "trusted.overlay.impure",
        ],
    )
    monkeypatch.setattr(
        guest.os,
        "getxattr",
        lambda _path, name, **_kwargs: b"" if name.endswith("origin") else b"y",
    )
    assert guest._audit_upper(upper, [], [], ["packages"], []) == []
    monkeypatch.setattr(
        guest.os,
        "getxattr",
        lambda _path, name, **_kwargs: b"x" * 4097 if name.endswith("origin") else b"y",
    )
    assert guest._audit_upper(upper, [], [], ["packages"], []) == ["packages"]

    monkeypatch.setattr(
        guest.os,
        "listxattr",
        lambda *_args, **_kwargs: ["user.overlay.origin"],
    )
    assert guest._audit_upper(upper, [], [], ["packages"], []) == ["packages"]

    monkeypatch.setattr(
        guest.os,
        "listxattr",
        lambda *_args, **_kwargs: ["trusted.overlay.future-control"],
    )
    assert guest._audit_upper(upper, [], [], ["packages"], []) == ["packages"]

    monkeypatch.setattr(
        guest.os,
        "listxattr",
        lambda *_args, **_kwargs: ["trusted.overlay.redirect"],
    )
    assert guest._audit_upper(upper, [], [], ["packages"], []) == ["packages"]

    def denied(*_args, **_kwargs):
        raise PermissionError("no xattr visibility")

    monkeypatch.setattr(guest.os, "listxattr", denied)
    with pytest.raises(
        RuntimeError, match="cannot inspect validation overlay metadata"
    ):
        guest._audit_upper(upper, [], [], ["packages"], [])


def test_output_audit_bounds_inode_fanout_and_sparse_logical_bytes(
    monkeypatch, tmp_path
):
    upper = tmp_path / "upper"
    upper.mkdir()
    (upper / "one").write_text("1")
    (upper / "two").write_text("2")
    monkeypatch.setattr(guest, "MAX_AUDIT_ENTRIES", 1)
    with pytest.raises(guest.CandidatePolicyViolation, match="entry/path budget"):
        guest._audit_upper(upper, [], [], ["one", "two"], [])

    monkeypatch.setattr(guest, "MAX_AUDIT_ENTRIES", 100)
    monkeypatch.setattr(guest, "MAX_FILE_BYTES", 8)
    sparse = upper / "sparse"
    sparse.write_bytes(b"")
    guest.os.truncate(sparse, 9)
    with pytest.raises(guest.CandidatePolicyViolation, match="byte budget"):
        guest._audit_upper(upper, [], [], ["one", "two", "sparse"], [])


def test_tracked_digest_rejects_sparse_file_before_reading(monkeypatch, tmp_path):
    path = tmp_path / "tracked"
    path.write_bytes(b"")
    guest.os.truncate(path, 17)
    monkeypatch.setattr(guest, "MAX_FILE_BYTES", 16)

    class NeverRead:
        def __enter__(self):
            pytest.fail("oversized sparse input must be refused before opening")

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr(guest.Path, "open", lambda *_args, **_kwargs: NeverRead())
    with pytest.raises(RuntimeError, match="exceeds validation byte limit"):
        guest._digest(path, "file")


def test_trusted_harness_walk_is_bounded_without_path_rglob(monkeypatch, tmp_path):
    root = tmp_path / "base"
    (root / "test").mkdir(parents=True)
    (root / "test" / "one").write_text("1")
    monkeypatch.setattr(
        guest.Path,
        "rglob",
        lambda *_args, **_kwargs: pytest.fail("trusted walk must stream"),
    )
    monkeypatch.setattr(guest, "MAX_AUDIT_ENTRIES", 1)
    with pytest.raises(RuntimeError, match="resource budget|entry/path budget"):
        guest._tree_digest(root, ["test"])

    monkeypatch.setattr(guest, "MAX_AUDIT_ENTRIES", 100)
    digest = guest._tree_digest(root, ["test"])
    assert len(digest) == 64


def test_writable_scaffold_is_limited_to_declared_output_ancestors(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    upper = tmp_path / "upper"
    (lower / "packages" / "tool" / "src").mkdir(parents=True)
    (lower / "node_modules" / "bin").mkdir(parents=True)
    (lower / "packages").chmod(0o750)
    upper.mkdir()
    ownership = []
    monkeypatch.setattr(
        guest.os,
        "chown",
        lambda path, uid, gid: ownership.append((Path(path), uid, gid)),
    )

    scaffold = guest._seed_writable_directory_scaffold(
        lower, upper, ["node_modules"], ["packages/tool/dist"]
    )

    assert scaffold == {"packages", "packages/tool"}
    assert (upper / "packages" / "tool").is_dir()
    assert not (upper / "packages" / "tool" / "src").exists()
    assert (upper / "packages").lstat().st_mode & 0o777 == 0o750
    assert not (upper / "node_modules").exists()
    assert ownership
    assert all(
        item[1:] == (guest.CANDIDATE_UID, guest.CANDIDATE_GID) for item in ownership
    )


def test_trusted_base_mount_overlays_candidate_test_and_candidate_view_does_not(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    harness = tmp_path / "trusted"
    (lower / "test").mkdir(parents=True)
    (lower / "test" / "existing.spec.js").write_text("candidate weakened\n")
    (lower / "test" / "candidate-only.spec.js").write_text("candidate sidecar\n")
    (harness / "test").mkdir(parents=True)
    (harness / "test" / "existing.spec.js").write_text("trusted assertion\n")
    monkeypatch.setattr(guest, "_PRIVATE_ROOT", tmp_path / "private")
    monkeypatch.setattr(guest.shutil, "which", lambda name: "/bin/mount")
    monkeypatch.setattr(
        guest, "_seed_writable_directory_scaffold", lambda *_args: set()
    )
    monkeypatch.setattr(
        guest.Path,
        "rglob",
        lambda *_args, **_kwargs: pytest.fail("trusted snapshot must stream"),
    )
    monkeypatch.setattr(
        guest.shutil,
        "copytree",
        lambda *_args, **_kwargs: pytest.fail("trusted snapshot must be bounded"),
    )
    calls = []

    def mounted(argv, **_kwargs):
        calls.append(argv)
        if "overlay" in argv:
            (Path(argv[-1]) / "test").mkdir(parents=True)
            (Path(argv[-1]) / "test" / "existing.spec.js").write_text(
                "candidate weakened\n"
            )

    monkeypatch.setattr(guest.subprocess, "run", mounted)
    guest._mount_overlay(lower, [], "trusted-base", harness, ["test"], [], [])
    merged = tmp_path / "private" / "merged"
    assert [
        "/bin/mount",
        "--bind",
        str(tmp_path / "private" / "trusted-view" / "test"),
        str(merged / "test"),
    ] in calls
    assert ["/bin/mount", "-o", "remount,bind,ro", str(merged / "test")] in calls
    trusted_view = tmp_path / "private" / "trusted-view" / "test"
    assert trusted_view.parent.stat().st_mode & 0o777 == 0o700
    assert (trusted_view / "existing.spec.js").read_text() == "trusted assertion\n"
    assert not (trusted_view / "candidate-only.spec.js").exists()

    monkeypatch.setattr(guest, "_PRIVATE_ROOT", tmp_path / "candidate-private")
    calls.clear()
    guest._mount_overlay(lower, [], "candidate-head", harness, ["test"], [], [])
    assert not any(str(harness / "test") in argv for argv in calls)


def test_trusted_base_mount_refuses_over_budget_before_snapshot_or_bind(
    monkeypatch, tmp_path
):
    lower = tmp_path / "lower"
    harness = tmp_path / "trusted"
    (lower / "test").mkdir(parents=True)
    (harness / "test").mkdir(parents=True)
    (harness / "test" / "one").write_text("1")
    (harness / "test" / "two").write_text("2")
    monkeypatch.setattr(guest, "_PRIVATE_ROOT", tmp_path / "private")
    monkeypatch.setattr(guest.shutil, "which", lambda name: "/bin/mount")
    monkeypatch.setattr(
        guest, "_seed_writable_directory_scaffold", lambda *_args: set()
    )
    monkeypatch.setattr(guest, "MAX_AUDIT_ENTRIES", 1)
    calls = []

    def mounted(argv, **_kwargs):
        calls.append(argv)
        if "overlay" in argv:
            (Path(argv[-1]) / "test").mkdir(parents=True)

    monkeypatch.setattr(guest.subprocess, "run", mounted)
    with pytest.raises(RuntimeError, match="trusted harness exceeds resource budget"):
        guest._mount_overlay(lower, [], "trusted-base", harness, ["test"], [], [])

    snapshot = tmp_path / "private" / "trusted-view" / "test"
    assert not snapshot.exists()
    assert not any(
        argv[1:2] == ["--bind"] and str(harness / "test") in argv for argv in calls
    )


def test_trusted_mount_target_refuses_symlink_ancestor_and_type_drift(tmp_path):
    merged = tmp_path / "merged"
    source = tmp_path / "trusted" / "test"
    outside = tmp_path / "outside"
    source.mkdir(parents=True)
    outside.mkdir()
    merged.mkdir()
    (merged / "test").symlink_to(outside, target_is_directory=True)
    with pytest.raises(guest.CandidatePolicyViolation, match="symlink"):
        guest._trusted_mount_target(merged, "test", source)

    (merged / "test").unlink()
    (merged / "test").write_text("wrong type\n")
    with pytest.raises(guest.CandidatePolicyViolation, match="changed.*type"):
        guest._trusted_mount_target(merged, "test", source)


def test_candidate_harness_shape_violation_is_a_gate_failure(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(guest, "_load_manifest", lambda _contract: [])
    monkeypatch.setattr(guest, "_private_environment", lambda policy: policy)
    monkeypatch.setattr(guest, "_verify_lower", lambda *_args: None)
    monkeypatch.setattr(guest, "_verify_runtime", lambda *_args: None)
    monkeypatch.setattr(guest, "_verify_harness", lambda *_args: tmp_path)
    monkeypatch.setattr(
        guest,
        "_mount_overlay",
        lambda *_args: (_ for _ in ()).throw(
            guest.CandidatePolicyViolation("candidate made trusted path a symlink")
        ),
    )
    assert guest.main(["--contract-b64", _encoded(ordinal=2, total=2)]) == 22


def test_lower_must_be_an_independent_read_only_mount(monkeypatch, tmp_path):
    monkeypatch.setattr(
        guest.os, "statvfs", lambda _path: type("S", (), {"f_flag": 0})()
    )
    monkeypatch.setattr(guest.os.path, "ismount", lambda _path: True)
    with pytest.raises(RuntimeError, match="not read-only"):
        guest._verify_lower(tmp_path, [])

    monkeypatch.setattr(
        guest.os,
        "statvfs",
        lambda _path: type("S", (), {"f_flag": guest.os.ST_RDONLY})(),
    )
    monkeypatch.setattr(guest.os.path, "ismount", lambda _path: False)
    with pytest.raises(RuntimeError, match="not an independent mount"):
        guest._verify_lower(tmp_path, [])

    tracked = tmp_path / "tracked.txt"
    tracked.write_bytes(b"exact\n")
    monkeypatch.setattr(guest.os.path, "ismount", lambda _path: True)
    guest._verify_lower(
        tmp_path,
        [
            {
                "path": "tracked.txt",
                "kind": "file",
                "mode": tracked.lstat().st_mode & 0o777,
                "sha256": guest.hashlib.sha256(b"exact\n").hexdigest(),
            }
        ],
    )
    tracked.write_bytes(b"drift\n")
    with pytest.raises(RuntimeError, match="digest drift"):
        guest._verify_lower(
            tmp_path,
            [
                {
                    "path": "tracked.txt",
                    "kind": "file",
                    "mode": 0o644,
                    "sha256": "0" * 64,
                }
            ],
        )


def test_runtime_store_and_every_declared_path_must_exist_and_be_read_only(
    monkeypatch, tmp_path
):
    store = tmp_path / "nix" / "store"
    runtime = store / (("a" * 32) + "-runtime")
    (runtime / "bin").mkdir(parents=True)
    shell = runtime / "bin" / "bash"
    shell.write_text("#!/bin/sh\n")
    shell.chmod(0o755)
    contract = {
        "shell_program": str(shell),
        "process_environment": {"PATH": str(runtime / "bin")},
    }
    matcher = type(
        "R",
        (),
        {
            "fullmatch": staticmethod(
                lambda value: str(value).startswith(str(store) + "/")
            )
        },
    )()
    monkeypatch.setattr(guest, "_STORE_PATH_RE", matcher)
    monkeypatch.setattr(
        guest.os.path, "ismount", lambda path: Path(path) == Path("/nix/store")
    )
    monkeypatch.setattr(
        guest.os,
        "statvfs",
        lambda _path: type("S", (), {"f_flag": guest.os.ST_RDONLY})(),
    )
    guest._verify_runtime(contract)

    monkeypatch.setattr(
        guest.os, "statvfs", lambda _path: type("S", (), {"f_flag": 0})()
    )
    with pytest.raises(RuntimeError, match="read-only mount"):
        guest._verify_runtime(contract)

    monkeypatch.setattr(
        guest.os,
        "statvfs",
        lambda _path: type("S", (), {"f_flag": guest.os.ST_RDONLY})(),
    )
    shell.unlink()
    with pytest.raises(RuntimeError, match="absent from guest closure"):
        guest._verify_runtime(contract)


def test_bounded_capture_keeps_decisive_tail_within_the_exact_byte_cap():
    capture = guest._BoundedCapture()
    capture.add(b"early diagnostic\n")
    for _ in range(17):
        capture.add(b"\x1b[31mnoisy jest output\x1b[0m\n" * 1024)
    capture.add(b"FAIL decisive-suite.test.js: expected teardown\n")

    rendered = capture.render()

    assert rendered.startswith("early diagnostic\n")
    assert "candidate-output byte(s) omitted" in rendered
    assert rendered.endswith("FAIL decisive-suite.test.js: expected teardown\n")
    assert len(rendered.encode("utf-8")) <= guest.MAX_OUTPUT_BYTES


def test_harness_outputs_keep_generated_leaves_removable_and_pin_sources(monkeypatch, tmp_path):
    source = tmp_path / 'test'
    (source / 'fixtures/scene').mkdir(parents=True)
    (source / 'fixtures/scene/index.ts').write_text('source')
    (source / 'fixtures/scene/main.crdt').write_bytes(b'')
    (source / 'fixture.spec.ts').write_text('assertion')
    owned = []
    monkeypatch.setattr(guest.os, 'chown', lambda path, *_: owned.append(path))
    protected = guest._prepare_harness_outputs(
        source, ['fixtures/scene/bin', 'fixtures/scene/index.js'],
        ['fixtures/scene/main.crdt'],
    )
    assert set(protected) == {source / 'fixture.spec.ts', source / 'fixtures/scene/index.ts'}
    assert source / 'fixtures/scene' in owned
    assert source / 'fixtures/scene/main.crdt' in owned
    assert not (source / 'fixtures/scene/bin').exists()
    assert not (source / 'fixtures/scene/index.js').exists()
    with pytest.raises(RuntimeError, match='shadows source'):
        guest._prepare_harness_outputs(source, ['fixtures'], [])
    with pytest.raises(RuntimeError, match='not a source file'):
        guest._prepare_harness_outputs(source, [], ['fixtures/absent.crdt'])


def test_harness_output_audit_checks_sources_modes_removals_and_additions(tmp_path):
    baseline = tmp_path / 'baseline'
    (baseline / 'scene').mkdir(parents=True)
    (baseline / 'scene/source.ts').write_text('trusted')
    (baseline / 'scene/main.crdt').write_bytes(b'')
    source = tmp_path / 'copy'
    guest._copy_trusted_directory(baseline, source)
    outputs = ['scene/bin', 'scene/index.js']
    (source / 'scene/bin').mkdir()
    (source / 'scene/bin/game.js').write_text('generated')
    (source / 'scene/index.js').write_text('generated')
    assert guest._audit_harness_outputs(source, baseline, outputs) == []
    # Removing and recreating generated roots is valid, unlike a bind mount root.
    (source / 'scene/bin/game.js').unlink()
    (source / 'scene/bin').rmdir()
    (source / 'scene/bin').mkdir()
    assert guest._audit_harness_outputs(source, baseline, outputs) == []
    (source / 'scene/source.ts').write_text('forged')
    (source / 'scene/main.crdt').chmod(0o600)
    (source / 'extra.spec.ts').write_text('unapproved')
    assert set(guest._audit_harness_outputs(source, baseline, outputs)) == {
        'scene/source.ts', 'scene/main.crdt', 'extra.spec.ts'
    }
    (source / 'scene/source.ts').unlink()
    assert 'scene/source.ts' in guest._audit_harness_outputs(source, baseline, outputs)


def test_trusted_output_mounts_pin_files_instead_of_output_roots(monkeypatch, tmp_path):
    lower = tmp_path / 'lower'
    harness = tmp_path / 'harness'
    (lower / 'test').mkdir(parents=True)
    (harness / 'test').mkdir(parents=True)
    (harness / 'test/check.spec.js').write_text('trusted assertion')
    private = tmp_path / 'private'
    monkeypatch.setattr(guest, '_PRIVATE_ROOT', private)
    monkeypatch.setattr(guest.shutil, 'which', lambda _: '/bin/mount')
    monkeypatch.setattr(guest.os, 'chown', lambda *_: None)
    calls = []

    def mount(argv, **_kwargs):
        calls.append(argv)
        if 'overlay' in argv:
            (Path(argv[-1]) / 'test').mkdir()

    monkeypatch.setattr(guest.subprocess, 'run', mount)
    merged, _ = guest._mount_overlay(
        lower, [], 'trusted-base', harness, ['test'],
        ['test/bin', 'test/generated.js'], [],
    )
    assert ['/bin/mount', '-o', 'remount,bind,ro', str(merged / 'test/check.spec.js')] in calls
    assert ['/bin/mount', '-o', 'remount,bind,ro', str(merged / 'test')] not in calls
    assert not any(argv[-1] in {str(merged / 'test/bin'), str(merged / 'test/generated.js')} for argv in calls)
    assert not (private / 'trusted-view/test/bin').exists()


def test_candidate_output_view_pins_sources_but_allows_regeneration(monkeypatch, tmp_path):
    lower = tmp_path / 'lower'
    (lower / 'test/scene').mkdir(parents=True)
    (lower / 'test/scene/source.ts').write_text('candidate source')
    (lower / 'test/scene/main.crdt').write_bytes(b'')
    monkeypatch.setattr(guest, '_PRIVATE_ROOT', tmp_path / 'private')
    monkeypatch.setattr(guest.shutil, 'which', lambda _: '/bin/mount')
    monkeypatch.setattr(guest.os, 'chown', lambda *_: None)
    calls = []

    def mount(argv, **_kwargs):
        calls.append(argv)
        if 'overlay' in argv:
            guest._copy_trusted_directory(lower / 'test', Path(argv[-1]) / 'test')

    monkeypatch.setattr(guest.subprocess, 'run', mount)
    merged, _ = guest._mount_overlay(
        lower, [], 'candidate-head', tmp_path / 'unused', ['test'],
        ['test/scene/bin', 'test/scene/source.js'], ['test/scene/main.crdt'],
    )
    assert ['/bin/mount', '-o', 'remount,bind,ro', str(merged / 'test/scene/source.ts')] in calls
    assert not any(argv[-1] == str(merged / 'test/scene/main.crdt') for argv in calls)
    assert not any(argv[-1] == str(merged / 'test/scene/bin') for argv in calls)

    monkeypatch.setattr(guest, '_PRIVATE_ROOT', tmp_path / 'collision')
    with pytest.raises(guest.CandidatePolicyViolation, match='shadows source'):
        guest._mount_overlay(lower, [], 'candidate-head', tmp_path / 'unused', ['test'], ['test/scene'], [])


def test_harness_mount_plan_pins_ancestors_and_collapses_immutable_subtrees(tmp_path):
    (tmp_path / 'fixture/bin').mkdir(parents=True)
    (tmp_path / 'fixture/input.ts').write_text('source')
    (tmp_path / 'fixture/main.crdt').write_bytes(b'')
    (tmp_path / 'immutable/deep').mkdir(parents=True)
    (tmp_path / 'immutable/deep/assertion.ts').write_text('assertion')
    assert guest._harness_mount_plan(tmp_path, ['fixture/bin'], ['fixture/main.crdt']) == [
        ('.', False), ('fixture', False), ('immutable', True), ('fixture/input.ts', True)
    ]
