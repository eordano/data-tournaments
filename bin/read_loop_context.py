"""Build a model-only view without redundant, proven-unchanged read exchanges."""
import json
import hashlib
import re
import shlex


def immutable_git_read(args, output):
    command = args.get("command")
    if (not isinstance(command, str) or any(c in command for c in "\n\r`$;<>")
            or type(output.get("exit_code")) is not int or output["exit_code"] != 0
            or output.get("error") or output.get("truncated")
            or not isinstance(output.get("output"), str) or not output["output"]):
        return None
    if re.search(r"(?:^|\n)(?:fatal:|error:|grep:|head:|git:)", output["output"]):
        return None
    words = shlex.split(command)
    directory = None
    if len(words) >= 3 and words[0] == "cd" and words[1].startswith("/") and words[2] == "&&":
        directory, words = words[1], words[3:]
    if (len(words) not in (11, 14) or words[:2] != ["git", "show"]
            or not re.fullmatch(r"(?:HEAD(?:\^|~[0-9]+)?|[a-f0-9]{7,40}):[A-Za-z0-9_./-]+", words[2])
            or words[3:6] != ["|", "grep", "-n"] or words[6].startswith("-")
            or words[7] != "-B" or not words[8].isdigit()
            or words[9] != "-A" or not words[10].isdigit()):
        return None
    if len(words) == 14 and (words[11:13] != ["|", "head"] or not re.fullmatch(r"-[0-9]+", words[13])):
        return None
    return json.dumps([directory, words[2], words[6], hashlib.sha256(output["output"].encode()).hexdigest()])



def compact_unchanged_reads(messages):
    if not isinstance(messages, list):
        return messages, 0
    result, known, git_reads = [], set(), set()
    git_scope = None
    removed = index = 0
    while index < len(messages):
        message = messages[index]
        try:
            calls = message.get('tool_calls', [])
            response = messages[index + 1]
            if (message.get('role') != 'assistant'
                    or len(calls) != 1 or calls[0]['function']['name'] not in ('read_file', 'terminal', 'shell')
                    or response.get('role') != 'tool'
                    or not calls[0].get('id') or response.get('tool_call_id') != calls[0]['id']):
                raise ValueError('Not an isolated read exchange')
            args = json.loads(calls[0]['function']['arguments'])
            output = json.loads(response['content'])
            if not isinstance(args, dict) or not isinstance(output, dict):
                raise ValueError('Unknown tool data')
            if calls[0]['function']['name'] in ('terminal', 'shell'):
                key = immutable_git_read(args, output)
                if key is None:
                    raise ValueError('Not an immutable Git read')
                scope = json.loads(key)[0]
                if scope != git_scope:
                    git_reads.clear()
                    git_scope = scope
                if (key in git_reads and message.get('content') in (None, '')
                        and message.get('reasoning_content') in (None, '')):
                    removed += 1
                else:
                    result.extend((message, response))
                    git_reads.add(key)
                index += 2
                continue
            if not isinstance(args, dict) or not isinstance(args.get('path'), str) or not isinstance(output, dict):
                raise ValueError('Unknown read shape')
            key = json.dumps(args, sort_keys=True)
            unchanged = (output.get('status') == 'unchanged' and output.get('dedup') is True
                         and output.get('content_returned') is False and not output.get('error')
                         and output.get('path') == args['path'] and not output.get('content'))
            if (key in known and unchanged and message.get('content') in (None, '')
                    and message.get('reasoning_content') in (None, '')):
                removed += 1
            else:
                result.extend((message, response))
                if isinstance(output.get('content'), str) and output['content'] and not output.get('error'):
                    known.add(key)
                elif not unchanged:
                    known.discard(key)
            index += 2
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            known.clear()
            git_reads.clear()
            git_scope = None
            result.append(message)
            index += 1
    if removed:
        result.append({'role': 'user', 'content':
            f'Context maintenance: {removed} duplicate read_file exchanges or immutable Git reads returned unchanged file contents '
            'and have been omitted here. The original file contents remain above. '
            'No edits or checks occurred in those omitted exchanges.'})
    return result, removed
