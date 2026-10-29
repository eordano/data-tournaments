import json
import pytest
from bin.pr_replay_capture import capture


def test_capture_keeps_exact_record_without_importing_other_runs():
    record = {'id': 'chatcmpl-abc', 'prompt': 'original input', 'completion': 'actual output'}
    records, missing = capture('12:00:00 - agent.conversation_loop - INFO - API call #1: ok id=chatcmpl-abc\n12:00:01 - agent.conversation_loop - INFO - API call #2: ok id=chatcmpl-def', [json.dumps(record), json.dumps({'id': 'chatcmpl-123'})])
    assert records == [record]
    assert missing == ['chatcmpl-def']


def test_conflicting_provenance_is_rejected():
    with pytest.raises(ValueError):
        capture('12:00:00 - agent.conversation_loop - INFO - API call #1: ok id=chatcmpl-abc', [json.dumps({'id': 'chatcmpl-abc', 'completion': output}) for output in ('a', 'b')])


def test_arbitrary_ids_in_tool_output_are_not_provenance():
    assert capture('tool output: id=chatcmpl-abc', [json.dumps({'id': 'chatcmpl-abc'})]) == ([], [])
