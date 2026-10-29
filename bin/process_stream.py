"""Run a child process with bounded lifetime, live output, and retained evidence."""

from __future__ import annotations

import os
import codecs
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TextIO, Callable
from bin import process_supervisor


MAX_CAPTURE_BYTES = 128 * 1024
MAX_LIVE_BYTES = 32 * 1024
MAX_AGENT_LIVE_BYTES = 8 * 1024 * 1024
MAX_FINAL_TAIL_BYTES = 8 * 1024
_READ_CHUNK_BYTES = 8192


class _BoundedCapture:
    def __init__(self, limit: int = MAX_CAPTURE_BYTES):
        self.limit = limit
        self.head_limit = limit // 4
        self.tail_limit = limit - self.head_limit
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if len(self.head) < self.head_limit:
            take = min(len(chunk), self.head_limit - len(self.head))
            self.head.extend(chunk[:take])
            chunk = chunk[take:]
        if chunk:
            self.tail.extend(chunk)
            excess = len(self.tail) - self.tail_limit
            if excess > 0:
                del self.tail[:excess]

    def render(self) -> bytes:
        if self.total <= self.limit:
            return bytes(self.head + self.tail)
        omitted = self.total - len(self.head) - len(self.tail)
        marker = f"\n[... {omitted} output bytes omitted ...]\n".encode()
        return bytes(self.head) + marker + bytes(self.tail)


def _write_live(destination: TextIO, chunk: bytes, state: dict) -> None:
    limit = state.get("limit", MAX_LIVE_BYTES)
    decoder = state.setdefault("decoder", codecs.getincrementaldecoder("utf-8")(errors="replace"))
    if state["written"] < limit:
        take = min(len(chunk), limit - state["written"])
        destination.write(decoder.decode(chunk[:take]))
        destination.flush()
        state["written"] += take
        chunk = chunk[take:]
    if chunk and not state["suppressed"]:
        destination.write(
            f"\n[... live output capped after {limit} bytes; "
            "bounded evidence retains head and tail ...]\n"
        )
        destination.flush()
        state["suppressed"] = True


def _process_group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    return True


def _quiesce_process_group(process_group: int) -> None:
    """Ensure no same-session descendant survives a completed command backend."""
    try:
        os.killpg(process_group, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 2
    while _process_group_exists(process_group) and time.monotonic() < deadline:
        time.sleep(0.02)
    if not _process_group_exists(process_group):
        return
    try:
        os.killpg(process_group, signal.SIGKILL)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 5
    while _process_group_exists(process_group) and time.monotonic() < deadline:
        time.sleep(0.02)
    if _process_group_exists(process_group):
        raise RuntimeError("process group did not stop after SIGKILL")


def run_with_live_output(
    argv: list[str],
    *,
    cwd: str | Path,
    timeout: float,
    env: dict[str, str] | None = None,
    stream: TextIO | None = None,
    live_limit_bytes: int = MAX_LIVE_BYTES,
    stop_when: Callable[[bytes], str | None] | None = None,
) -> tuple[int, str, bool]:
    """Bound process group, retained evidence, and live journal output."""
    if type(live_limit_bytes) is not int or not 1 <= live_limit_bytes <= MAX_AGENT_LIVE_BYTES:
        raise ValueError("Invalid bounded live output limit")
    destination = stream if stream is not None else sys.stdout
    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(process_supervisor.__file__).resolve()),
            "--",
            *argv,
        ],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        start_new_session=True,
    )
    capture = _BoundedCapture()
    live = {"written": 0, "suppressed": False, "limit": live_limit_bytes}
    reader_error: list[BaseException] = []
    stop_reason: list[str] = []
    stop_requested = threading.Event()

    def pump() -> None:
        assert proc.stdout is not None
        try:
            while chunk := proc.stdout.read(_READ_CHUNK_BYTES):
                capture.add(chunk)
                _write_live(destination, chunk, live)
                if stop_when is not None and not stop_requested.is_set():
                    reason = stop_when(chunk)
                    if reason:
                        stop_reason.append(reason)
                        stop_requested.set()
            if "decoder" in live:
                destination.write(live["decoder"].decode(b"", final=True))
                destination.flush()
        except BaseException as exc:
            reader_error.append(exc)

    reader = threading.Thread(target=pump, name="bounded-process-output", daemon=True)
    reader.start()
    timed_out = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stop_requested.is_set() or reader_error:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                returncode = proc.wait(timeout=min(remaining, 0.25))
                break
            except subprocess.TimeoutExpired:
                continue
    except subprocess.TimeoutExpired:
        timed_out = not stop_requested.is_set() and not reader_error
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            # The subreaper synchronously TERM/KILL/reaps even setsid/double-fork
            # descendants before it exits. Keep it alive long enough to finish.
            returncode = proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            returncode = proc.wait(timeout=2)
    _quiesce_process_group(proc.pid)
    reader.join(timeout=10)
    if reader.is_alive() and proc.stdout is not None:
        proc.stdout.close()
        reader.join(timeout=1)
    if reader.is_alive():
        raise RuntimeError("process output reader did not stop")
    if reader_error:
        error = reader_error[0]
        code = getattr(error, "sqlite_errorname", None)
        diagnostic = f" [{code}]" if code else ""
        raise RuntimeError(f"process output reader failed: {error}{diagnostic}") from error
    if live["suppressed"]:
        # The prefix is commonly VM boot chatter. Preserve the terminal
        # diagnostic in the live ledger too, without making output unbounded.
        destination.write("\n[final output tail after live-output limit]\n")
        destination.write(bytes(capture.tail)[-MAX_FINAL_TAIL_BYTES:].decode("utf-8", errors="replace"))
        destination.flush()
    if stop_reason:
        diagnostic = "\nAgent stuck: " + stop_reason[0] + "\n"
        capture.add(diagnostic.encode())
        destination.write(diagnostic)
        destination.flush()
    return returncode, capture.render().decode("utf-8", errors="replace"), timed_out
