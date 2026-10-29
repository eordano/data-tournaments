"""Resource-bound subprocess output capture regressions."""

from __future__ import annotations

import io
import sys
import time

from bin import process_stream


def test_short_output_is_preserved_exactly(tmp_path):
    live = io.StringIO()
    code, retained, timed_out = process_stream.run_with_live_output(
        [sys.executable, "-c", "print('small evidence')"],
        cwd=tmp_path,
        timeout=10,
        stream=live,
    )

    assert code == 0
    assert not timed_out
    assert retained == "small evidence\n"
    assert live.getvalue() == retained


def test_one_huge_line_has_bounded_live_and_retained_head_tail(tmp_path):
    live = io.StringIO()
    code, retained, timed_out = process_stream.run_with_live_output(
        [
            sys.executable,
            "-c",
            "import sys; "
            "sys.stdout.write('HEAD-' + 'x' * 300000 + '-TAIL\\n'); "
            "sys.stdout.flush()",
        ],
        cwd=tmp_path,
        timeout=10,
        stream=live,
    )

    assert code == 0
    assert not timed_out
    assert retained.startswith("HEAD-")
    assert retained.endswith("-TAIL\n")
    assert "output bytes omitted" in retained
    assert len(retained.encode()) < process_stream.MAX_CAPTURE_BYTES + 100
    assert "live output capped" in live.getvalue()
    assert live.getvalue().endswith(retained[-100:])
    assert len(live.getvalue().encode()) < process_stream.MAX_LIVE_BYTES + process_stream.MAX_FINAL_TAIL_BYTES + 300


def test_successful_leader_cannot_leave_a_setsid_double_fork_writer(tmp_path):
    sentinel = tmp_path / "late-write"
    script = (
        "import os,sys,time\n"
        "pid=os.fork()\n"
        "if pid:\n"
        " sys.exit(0)\n"
        "os.setsid()\n"
        "pid=os.fork()\n"
        "if pid:\n"
        " sys.exit(0)\n"
        "time.sleep(0.4)\n"
        f"open({str(sentinel)!r},'w').write('escaped')\n"
    )
    started = time.monotonic()
    code, _retained, timed_out = process_stream.run_with_live_output(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        timeout=10,
        stream=io.StringIO(),
    )

    assert code == 0
    assert not timed_out
    assert time.monotonic() - started < 5
    time.sleep(0.6)
    assert not sentinel.exists()


def test_timeout_cannot_leave_sigterm_ignoring_setsid_double_fork(tmp_path):
    sentinel = tmp_path / "late-timeout-write"
    script = (
        "import os,signal,sys,time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "pid=os.fork()\n"
        "if pid:\n"
        " time.sleep(30)\n"
        " sys.exit(0)\n"
        "os.setsid()\n"
        "pid=os.fork()\n"
        "if pid:\n"
        " sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "time.sleep(1.5)\n"
        f"open({str(sentinel)!r},'w').write('escaped')\n"
    )
    started = time.monotonic()
    _code, _retained, timed_out = process_stream.run_with_live_output(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        timeout=0.2,
        stream=io.StringIO(),
    )

    assert timed_out
    assert time.monotonic() - started < 8
    time.sleep(1.7)
    assert not sentinel.exists()


def test_agent_progress_survives_large_boot_output(tmp_path):
    live = io.StringIO()
    code, _, timed_out = process_stream.run_with_live_output(
        [sys.executable, '-c', "print('boot' * 20000); print('Making API call #1/180...')"],
        cwd=tmp_path, timeout=10, stream=live,
        live_limit_bytes=process_stream.MAX_AGENT_LIVE_BYTES,
    )
    assert code == 0 and not timed_out
    assert 'Making API call #1/180...' in live.getvalue()
    assert 'live output capped' not in live.getvalue()


def test_utf8_split_across_reads_does_not_become_replacement_glyphs():
    live = io.StringIO()
    state = {'written': 0, 'suppressed': False}
    text = '⚠ Reading → file'
    for byte in text.encode():
        process_stream._write_live(live, bytes([byte]), state)
    assert live.getvalue() == text


def test_failed_output_sink_stops_child_before_run_deadline(tmp_path):
    import pytest

    class BrokenSink:
        def write(self, text):
            raise OSError('ledger unavailable')

    started = time.monotonic()
    with pytest.raises(RuntimeError, match='process output reader failed: ledger unavailable'):
        process_stream.run_with_live_output(
            [sys.executable, '-c', "import time; print('output', flush=True); time.sleep(30)"],
            cwd=tmp_path, timeout=20, stream=BrokenSink())
    assert time.monotonic() - started < 10


def test_output_failure_retains_sqlite_extended_error(tmp_path):
    import sqlite3
    import pytest

    database = tmp_path / 'ledger.db'
    with sqlite3.connect(database) as conn:
        conn.execute('CREATE TABLE output(body TEXT)')

    class ReadOnlyLedger:
        def write(self, text):
            with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as conn:
                conn.execute('INSERT INTO output VALUES (?)', (text,))

    with pytest.raises(RuntimeError, match=r'\[SQLITE_READONLY\]') as caught:
        process_stream.run_with_live_output(
            [sys.executable, '-c', "print('output', flush=True)"],
            cwd=tmp_path, timeout=10, stream=ReadOnlyLedger())
    assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
