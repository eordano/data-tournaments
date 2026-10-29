import hashlib

import pytest

from bin.distill_patch_completion import distill_patch_completion

PROMPT = 'task and tool evidence\n<assistant><think>'
CALL = ('<tool_call>patch<arg_key>path</arg_key><arg_value>src/a.cs</arg_value>'
        '<arg_key>old_string</arg_key><arg_value>old\n  code</arg_value>'
        '<arg_key>new_string</arg_key><arg_value>new\n  code</arg_value></tool_call>')


def test_preserves_exact_action_and_prompt_without_admitting_training():
    completion = '</think>Repeated prose. </think> More prose.' + CALL
    pair, evidence = distill_patch_completion(PROMPT, completion)
    assert pair == {'prompt': PROMPT, 'completion': '</think>' + CALL}
    assert evidence['source_completion_sha256'] == hashlib.sha256(completion.encode()).hexdigest()
    assert evidence['tool_call_sha256'] == hashlib.sha256(CALL.encode()).hexdigest()
    assert evidence['training_eligible'] is False
    assert evidence['promotion_allowed'] is False


@pytest.mark.parametrize('completion', [
    CALL, '</think>' + CALL + CALL, '</think>' + CALL + 'More output',
    '</think>' + CALL.replace('patch<', 'terminal<', 1),
    '</think>' + CALL.replace('<arg_key>new_string', '<arg_key>old_string'),
    '</think>' + CALL.replace('</arg_value>', '', 1),
    '</think>' + CALL.replace('new\n  code', 'old\n  code'),
    '</think>' + CALL.replace('src/a.cs', ''),
])
def test_ambiguous_or_unsupported_completions_are_rejected(completion):
    with pytest.raises(ValueError):
        distill_patch_completion(PROMPT, completion)


def test_unknown_prompt_format_is_not_silently_reformatted():
    with pytest.raises(ValueError, match='serving boundary'):
        distill_patch_completion('plain user text', '</think>' + CALL)
