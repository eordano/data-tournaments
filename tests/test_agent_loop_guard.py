import io
import json
import sys
import time

import pytest
from bin.agent_loop_guard import AgentLoopGuard
from bin.process_stream import run_with_live_output


def warning(n, tool='read_file'):
    return (f'[Tool loop warning: repeated_exact_failure_warning; count={n}; '
            f'{tool} has failed {n} times with identical arguments. This looks like a loop; '
            'inspect the error and change strategy instead of retrying it unchanged.]\n')


def test_stops_on_fifth_reported_identical_failure_even_with_fragmented_ansi():
    guard = AgentLoopGuard()
    for _ in range(20):
        assert guard(warning(2).encode()) is None
    raw = ('\x1b[33m' + warning(5).rstrip() + '\x1b[0m\r\n').encode()
    for byte in raw:
        guard(bytes([byte]))
    assert guard.reason == 'read_file failed 5 times with identical arguments'


@pytest.mark.parametrize('text', [
    'read_file same.cs\n' * 100,
    'tool output: ' + warning(100),
    '"' + warning(100).strip() + '"\n',
    warning(5).replace('failed 5', 'failed 2'),
    ('x' * 10000) + warning(5),
])
def test_does_not_infer_stuck_from_repeated_calls_or_embedded_warning(text):
    guard = AgentLoopGuard()
    assert guard(text.encode()) is None
    assert guard(warning(5).encode()) is not None


def test_runner_kills_loop_before_late_action_and_keeps_stop_evidence(tmp_path):
    sentinel = tmp_path / 'should-not-exist'
    script = (f'import time\nprint({warning(5)!r}, flush=True)\n'
              f'time.sleep(2)\nopen({str(sentinel)!r}, "w").write("continued")\n')
    live = io.StringIO()
    guard = AgentLoopGuard()
    started = time.monotonic()
    code, output, timed_out = run_with_live_output(
        [sys.executable, '-c', script], cwd=tmp_path, timeout=30,
        stream=live, stop_when=guard,
    )
    assert code != 0
    assert not timed_out
    assert time.monotonic() - started < 5
    assert not sentinel.exists()
    assert 'Agent stuck: read_file failed 5 times' in output
    assert 'Agent stuck: read_file failed 5 times' in live.getvalue()


def diagnostic(result):
    return ('21:09:49 - agent.tool_executor - WARNING [20260918_210326_0c2ee8] - '
            'Tool terminal returned error (0.15s): ' + json.dumps(result) + '\n')


NO_MATCHES = dict(output='', exit_code=1, error=None,
                  exit_code_meaning='No matches found (not an error)')


def test_normal_grep_no_matches_does_not_abort_authoring():
    guard = AgentLoopGuard()
    raw = diagnostic(NO_MATCHES) + warning(5, 'terminal') + warning(5, 'terminal')
    for byte in raw.encode():
        assert guard(bytes([byte])) is None
    # Normal no-match diagnostics never exempt actual file-read failures.
    assert guard(warning(5).encode()) == 'read_file failed 5 times with identical arguments'


@pytest.mark.parametrize('replacement', [
    {'exit_code': 2}, {'exit_code': True}, {'error': 'permission denied'},
    {'output': 'grep: permission denied'}, {'exit_code_meaning': 'generic failure'},
])
def test_real_terminal_errors_still_stop_after_no_match(replacement):
    guard = AgentLoopGuard()
    guard(diagnostic(NO_MATCHES).encode())
    guard(diagnostic({**NO_MATCHES, **replacement}).encode())
    assert guard(warning(5, 'terminal').encode()) is not None


def test_no_match_exemption_does_not_leak_into_next_tool_call():
    guard = AgentLoopGuard()
    guard(diagnostic(NO_MATCHES).encode())
    guard(b'21:09:51 - root - DEBUG [session] - Tool call: terminal with args: {}...\n')
    assert guard(warning(5, 'terminal').encode()) is not None


def test_quoted_tool_output_cannot_supply_no_match_classification():
    guard = AgentLoopGuard()
    guard(('Tool output: ' + diagnostic(NO_MATCHES)).encode())
    assert guard(warning(5, 'terminal').encode()) is not None


def unchanged(n):
    return (f'[hermes note: this is the {n}th consecutive identical call to terminal with identical arguments returning the same result. '
            'Do not repeat it — change arguments, use a different tool, or proceed with what you have.]\n')


def test_successful_but_unchanged_loop_stops_without_exhausting_turns():
    guard = AgentLoopGuard()
    for _ in range(20):
        assert guard(unchanged(3).encode()) is None
    for byte in unchanged(8).encode():
        guard(bytes([byte]))
    assert guard.reason == 'terminal repeated 8 times with identical arguments and unchanged results'


def test_quoted_unchanged_note_is_not_a_supervisor_diagnostic():
    guard = AgentLoopGuard()
    assert guard(('Tool result: '+unchanged(80)).encode()) is None
    assert guard(('"'+unchanged(80).strip()+'"\n').encode()) is None


def cycle(n):
    return (f'[hermes note: the last {n} rounds repeated the same cycle of 2 tool calls '
            '(ending with terminal) with identical arguments and identical results. '
            'Do not repeat the batch — change arguments, use a different tool, or proceed with what you have.]\n')


def test_alternating_successful_search_cycle_stops_before_turn_limit():
    guard = AgentLoopGuard()
    for _ in range(20):
        assert guard(cycle(3).encode()) is None
    for byte in cycle(8).encode():
        guard(bytes([byte]))
    assert guard.reason == 'cycle of 2 tool calls repeated 8 rounds with unchanged results'


@pytest.mark.parametrize('prefix,suffix', [('Tool output: ', ''), ('"', '"'), ('x'*9000, '')])
def test_embedded_cycle_diagnostic_does_not_stop_run(prefix, suffix):
    guard = AgentLoopGuard()
    assert guard((prefix + cycle(80).strip() + suffix + '\n').encode()) is None
    assert guard(cycle(8).encode()) is not None


def read_block(n, **overrides):
    result = dict(error=f'BLOCKED: You have called read_file on this exact region {n} times '
                  'and the file has NOT changed. STOP calling read_file for this path — '
                  'the content from your earlier read_file result in this conversation is still current. '
                  'Proceed with your task using the information you already have.',
                  already_read=n, path='/workspace/source.cs')
    result.update(overrides)
    return ('10:20:00 - agent.tool_executor - WARNING [run] - '
            'Tool read_file returned error (0.01s): ' + json.dumps(result) + '\n')


def test_unchanged_read_blocks_stop_even_when_other_calls_are_interleaved():
    guard = AgentLoopGuard()
    for n in range(3, 5):
        assert guard(read_block(n).encode()) is None
        assert guard(b'10:20:00 - root - DEBUG - Tool call: terminal with args: {}\n') is None
    for byte in read_block(5).encode():
        guard(bytes([byte]))
    assert guard.reason == 'read_file repeated 5 times with identical arguments and unchanged results'


@pytest.mark.parametrize('line', [
    read_block(8, already_read=3), read_block(8, already_read='8'),
    read_block(8, path=None), read_block(8, error='file changed'),
    'tool output: ' + read_block(8), read_block(8).replace('Tool read_file', 'Tool terminal'),
])
def test_read_block_requires_consistent_trusted_unchanged_file_diagnostic(line):
    assert AgentLoopGuard()(line.encode()) is None
