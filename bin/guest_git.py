"""A disposable, single-commit Git view for an isolated authoring guest."""
from contextlib import contextmanager
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from bin.branch_author import _git_env, _worktree_git_argv


def _git(argv, **kwargs):
    return subprocess.run(argv, env=_git_env(), check=True, timeout=120,
                          stderr=subprocess.PIPE, **kwargs)


@contextmanager
def snapshot(control, *, include_parent=False):
    """Copy HEAD, optionally its single parent, without host Git configuration."""
    source = lambda *args: _worktree_git_argv(control, *args)
    head = _git(source("rev-parse", "HEAD"), stdout=subprocess.PIPE).stdout.strip()
    if not re.fullmatch(rb"[0-9a-f]{40}", head):
        raise ValueError("Guest Git requires a SHA-1 source commit")
    boundary = head
    if include_parent:
        parents = _git(source('show', '-s', '--format=%P', head.decode()), stdout=subprocess.PIPE).stdout.split()
        if len(parents) != 1:
            raise ValueError('Repair Git snapshot requires exactly one parent')
        boundary = parents[0]
    objects = _git(source("rev-list", "--objects", "--no-object-names", '--first-parent',
                          "--max-count=2" if include_parent else "--max-count=1", head.decode()), stdout=subprocess.PIPE).stdout
    if len(objects) > 32 * 1024 * 1024:
        raise ValueError("Guest Git snapshot object list exceeds 32 MiB")
    with tempfile.TemporaryDirectory(prefix="campaign-guest-git-") as temporary:
        root = Path(temporary)
        directory = root / "baseline.git"
        _git(["git", "init", "--bare", "--quiet", "--template=", str(directory)])
        command = lambda *args: ["git", f"--git-dir={directory}", *args]
        with (root / "snapshot.pack").open("w+b") as pack:
            # Do not reuse deltas against objects outside the selected snapshot.
            _git(source("-c", "pack.threads=2", "pack-objects", "--stdout",
                        "--no-reuse-delta", "--window=0", "--compression=1"),
                 input=objects, stdout=pack)
            if pack.tell() > 2 * 1024 * 1024 * 1024:
                raise ValueError("Guest Git snapshot pack exceeds 2 GiB")
            pack.seek(0)
            _git(command("index-pack", "--stdin"), stdin=pack, stdout=subprocess.PIPE)
        (directory / "HEAD").write_bytes(head + b"\n")
        (directory / "shallow").write_bytes(boundary + b"\n")
        for key, value in (("core.bare", "false"), ("core.hooksPath", "/dev/null"),
                           ("core.fsmonitor", "false")):
            _git(command("config", key, value))
        _git(command("read-tree", "HEAD"))
        yield directory


def environment(directory, worktree):
    return {
        "GIT_DIR": str(directory),
        "GIT_WORK_TREE": str(worktree),
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
    }


@contextmanager
def freeze(directory):
    """Expose the snapshot through the guest's existing read-only store mount."""
    binary = shutil.which("nix-store") or "/run/current-system/sw/bin/nix-store"
    with tempfile.TemporaryDirectory(prefix="campaign-guest-git-root-") as temporary:
        result = subprocess.run([binary, "--add", str(directory)], check=True,
                                capture_output=True, text=True, timeout=120)
        store_path = result.stdout.strip()
        if not re.fullmatch(r"/nix/store/[0-9a-z]{32}-baseline\.git", store_path):
            raise ValueError("Unexpected guest Git store path")
        # --add does not create a GC root, even with --add-root. Realise the
        # already-added path explicitly; failure must prevent guest execution.
        subprocess.run([binary, "--add-root", str(Path(temporary) / "pin"),
                        "--indirect", "--realise", store_path], check=True,
                       capture_output=True, text=True, timeout=120)
        if not (Path(temporary) / "pin").is_symlink():
            raise RuntimeError("Guest Git snapshot GC root was not created")
        yield Path(store_path)
