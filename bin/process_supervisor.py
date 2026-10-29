#!/usr/bin/env python3
"""Linux subreaper boundary for candidate-influenced host child processes."""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
import subprocess
import time

PR_SET_CHILD_SUBREAPER = 36


def _set_subreaper() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _parent_pid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError):
        return None
    return None


def _descendants(root: int) -> list[int]:
    parents: dict[int, list[int]] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        parent = _parent_pid(pid)
        if parent is not None:
            parents.setdefault(parent, []).append(pid)
    found: list[int] = []
    stack = list(parents.get(root, ()))
    while stack:
        pid = stack.pop()
        found.append(pid)
        stack.extend(parents.get(pid, ()))
    return found


def _reap() -> None:
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def _drive_descendants_to_exit(sig: int, deadline: float) -> bool:
    """Repeatedly signal/reap: descendants may fork while cleanup is in flight."""
    while time.monotonic() < deadline:
        _reap()
        descendants = _descendants(os.getpid())
        if not descendants:
            return True
        for pid in reversed(descendants):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        time.sleep(0.02)
    _reap()
    return not _descendants(os.getpid())


def _quiesce_descendants() -> None:
    # Candidate descendants get no post-gate grace window in which to mutate
    # worktree/control state. Repeated scans close fork-between-snapshot races.
    if not _drive_descendants_to_exit(signal.SIGKILL, time.monotonic() + 7):
        raise RuntimeError("candidate descendants survived SIGKILL")


def supervise(argv: list[str]) -> int:
    if not argv:
        raise ValueError("supervisor requires a child command")
    _set_subreaper()
    child = subprocess.Popen(argv, start_new_session=False)
    termination_signal: list[int] = []

    def terminate(signum, _frame):
        if not termination_signal:
            termination_signal.append(signum)
        # Do not return to the outer timeout path until detached descendants
        # are dead too. Killing only this process group is insufficient.
        _quiesce_descendants()

    old_term = signal.signal(signal.SIGTERM, terminate)
    old_int = signal.signal(signal.SIGINT, terminate)
    try:
        returncode = child.wait()
        _quiesce_descendants()
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
    if termination_signal:
        signal.signal(termination_signal[0], signal.SIG_DFL)
        os.kill(os.getpid(), termination_signal[0])
        raise AssertionError("self-signal returned")
    if returncode < 0:
        signal.signal(-returncode, signal.SIG_DFL)
        os.kill(os.getpid(), -returncode)
        raise AssertionError("self-signal returned")
    return returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    return supervise(command)


if __name__ == "__main__":
    raise SystemExit(main())
