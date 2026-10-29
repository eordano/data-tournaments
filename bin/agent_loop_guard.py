"""Stop unattended Hermes runs that ignore repeated failure or no-progress warnings.

Consumes bounded, complete diagnostic lines, not tool-call text or model prose.
The count is Hermes's observed failure count; duplicate log copies do not count
as additional failures. This is a liveness stop, never evidence of a fixed bug.
"""
from __future__ import annotations

import codecs
import json
import re

FAILURE_LIMIT = 5
REPEAT_LIMIT = 8
_MAX_LINE = 8192
_ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_WARNING = re.compile(
    r'\[Tool loop warning: repeated_exact_failure_warning; count=([1-9][0-9]{0,5}); '
    r'([A-Za-z_][A-Za-z0-9_]{0,99}) has failed ([1-9][0-9]{0,5}) times with identical arguments\. '
    r'This looks like a loop; inspect the error and change strategy instead of retrying it unchanged\.\]'
)
_UNCHANGED = re.compile(
    r'\[hermes note: this is the ([1-9][0-9]{0,5})(?:st|nd|rd|th) consecutive identical call to '
    r'([A-Za-z_][A-Za-z0-9_]{0,99}) with identical arguments returning the same result\. '
    r'Do not repeat it — change arguments, use a different tool, or proceed with what you have\.\]'
)
_CYCLE = re.compile(
    r'\[hermes note: the last ([1-9][0-9]{0,5}) rounds repeated the same cycle of '
    r'([1-9][0-9]{0,3}) tool calls \(ending with ([A-Za-z_][A-Za-z0-9_]{0,99})\) '
    r'with identical arguments and identical results\. '
    r'Do not repeat the batch — change arguments, use a different tool, or proceed with what you have\.\]'
)
_LOG_PREFIX = r'\d{2}:\d{2}:\d{2} - '
_TOOL_START = re.compile(_LOG_PREFIX + r'root - DEBUG(?: \[[^\]\r\n]+\])? - Tool call: ')
_TOOL_ERROR = re.compile(
    _LOG_PREFIX + r'agent\.tool_executor - WARNING(?: \[[^\]\r\n]+\])? - '
    r'Tool ([a-z_]+) returned error \([0-9.]+s\): (\{.*\})'
)
_READ_BLOCK = re.compile(
    r'BLOCKED: You have called read_file on this exact region ([1-9][0-9]{0,5}) times '
    r'and the file has NOT changed\. STOP calling read_file for this path — '
    r'the content from your earlier read_file result in this conversation is still current\. '
    r'Proceed with your task using the information you already have\.'
)


class AgentLoopGuard:
    def __init__(self):
        self.reason = None
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self._line = ''
        self._overflow = False
        self._terminal_no_matches = False

    def _observe_result(self, line):
        if _TOOL_START.match(line):
            self._terminal_no_matches = False
        error = _TOOL_ERROR.fullmatch(line)
        if error:
            self._terminal_no_matches = False
            try:
                result = json.loads(error[2])
            except (ValueError, RecursionError):
                return
            if not isinstance(result, dict):
                return
            read_block = _READ_BLOCK.fullmatch(str(result.get('error', '')))
            count = result.get('already_read')
            if (error[1] == 'read_file' and read_block and type(count) is int
                    and count == int(read_block[1]) and count >= FAILURE_LIMIT
                    and isinstance(result.get('path'), str) and result['path']):
                self.reason = f'read_file repeated {count} times with identical arguments and unchanged results'
                return
            # Hermes currently counts grep's normal no-match exit as a failure
            # even while explicitly classifying it as not an error. Do not
            # terminate authoring for that diagnostic; the turn/time caps apply.
            self._terminal_no_matches = (
                error[1] == 'terminal'
                and type(result.get('exit_code')) is int
                and result['exit_code'] == 1
                and 'error' in result and result['error'] is None
                and result.get('output') == ''
                and result.get('exit_code_meaning') == 'No matches found (not an error)'
            )

    def __call__(self, chunk: bytes) -> str | None:
        if self.reason:
            return self.reason
        for part in self._decoder.decode(chunk).splitlines(keepends=True):
            complete = part.endswith(('\n', '\r'))
            if not self._overflow:
                self._line += part
                if len(self._line) > _MAX_LINE:
                    self._line = ''
                    self._overflow = True
                    self._terminal_no_matches = False
            if complete:
                if not self._overflow:
                    line = _ANSI.sub('', self._line).strip()
                    self._observe_result(line)
                    if self.reason:
                        return self.reason
                    cycle = _CYCLE.fullmatch(line)
                    if cycle and int(cycle[1]) >= REPEAT_LIMIT:
                        self.reason = f'cycle of {cycle[2]} tool calls repeated {cycle[1]} rounds with unchanged results'
                        return self.reason
                    unchanged = _UNCHANGED.fullmatch(line)
                    if unchanged and int(unchanged[1]) >= REPEAT_LIMIT:
                        self.reason = f'{unchanged[2]} repeated {unchanged[1]} times with identical arguments and unchanged results'
                        return self.reason
                    match = _WARNING.fullmatch(line)
                    if (match and match[1] == match[3] and int(match[1]) >= FAILURE_LIMIT
                            and not (match[2] == 'terminal' and self._terminal_no_matches)):
                        self.reason = f'{match[2]} failed {match[1]} times with identical arguments'
                        return self.reason
                self._line = ''
                self._overflow = False
        return None
