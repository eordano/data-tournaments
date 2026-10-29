"""Extract an exact patch action without treating extraction as training admission."""
import hashlib
import re


def distill_patch_completion(prompt, completion):
    if not isinstance(prompt, str) or not isinstance(completion, str):
        raise ValueError('Expected string prompt and completion')
    if not prompt.endswith('<assistant><think>') or not completion.startswith('</think>'):
        raise ValueError('Unsupported serving boundary')
    if completion.count('<tool_call>') != 1 or completion.count('</tool_call>') != 1:
        raise ValueError('Expected exactly one complete tool call')
    start = completion.index('<tool_call>')
    call = completion[start:]
    if not call.endswith('</tool_call>'):
        raise ValueError('Unexpected content after the tool call')
    body = call[len('<tool_call>'):-len('</tool_call>')]
    if not body.startswith('patch<arg_key>'):
        raise ValueError('Only patch actions are supported')
    args = body[len('patch'):]
    matches = list(re.finditer(r'<arg_key>([^<>]+)</arg_key><arg_value>(.*?)</arg_value>', args, re.S))
    if ''.join(m.group() for m in matches) != args:
        raise ValueError('Malformed patch arguments')
    keys = [m[1] for m in matches]
    if len(keys) != len(set(keys)) or set(keys) != {'path', 'old_string', 'new_string'}:
        raise ValueError('Unexpected or duplicate patch arguments')
    values = {m[1]: m[2] for m in matches}
    if not values['path'] or not values['old_string'] or values['old_string'] == values['new_string']:
        raise ValueError('Patch must identify an actual replacement')
    derived = '</think>' + call
    digest = lambda text: hashlib.sha256(text.encode()).hexdigest()
    return {'prompt': prompt, 'completion': derived}, {
        'prompt_sha256': digest(prompt),
        'source_completion_sha256': digest(completion),
        'completion_sha256': digest(derived),
        'tool_call_sha256': digest(call),
        'transformation': 'Remove prose between the original closing-think marker and exact patch action',
        'training_eligible': False,
        'promotion_allowed': False,
    }
