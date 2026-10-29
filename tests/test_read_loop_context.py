import copy
import json

from bin.read_loop_context import compact_unchanged_reads


def exchange(identity, output, args=None):
    return [{'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': identity, 'function': {'name': 'read_file', 'arguments': json.dumps(args or {'path': 'a'})}}]},
        {'role': 'tool', 'tool_call_id': identity, 'content': json.dumps(output)}]


UNCHANGED = {'status': 'unchanged', 'dedup': True, 'content_returned': False, 'path': 'a'}


def test_compaction_retains_source_and_does_not_mutate_audit_transcript():
    source = exchange('first', {'content': 'actual source'})
    transcript = source + exchange('second', UNCHANGED) + exchange('third', UNCHANGED)
    original = copy.deepcopy(transcript)
    view, count = compact_unchanged_reads(transcript)
    assert transcript == original
    assert count == 2
    assert view[:2] == source
    assert len(view) == 3
    assert '2 duplicate read_file exchanges' in view[-1]['content']


def test_missing_source_or_different_range_cannot_be_compacted():
    for messages in [exchange('only', UNCHANGED),
                     exchange('first', {'content': 'page one'}, {'path': 'a', 'offset': 1}) +
                     exchange('second', UNCHANGED, {'path': 'a', 'offset': 2})]:
        assert compact_unchanged_reads(messages) == (messages, 0)


def test_original_read_preface_and_substantive_repeat_text_are_preserved():
    source = exchange('first', {'content': 'actual source'})
    source[0]['content'] = 'I will inspect the implementation.'
    repeat = exchange('second', UNCHANGED)
    repeat[0]['content'] = 'This contains additional reasoning that must remain visible.'
    messages = source + repeat + exchange('third', UNCHANGED)
    view, count = compact_unchanged_reads(messages)
    assert count == 1
    assert view[:4] == source + repeat
    assert len(view) == 5


def test_intervening_tool_or_user_boundary_invalidates_prior_read():
    for boundary in [{'role': 'tool', 'tool_call_id': 'patch', 'content': 'written'},
                     {'role': 'user', 'content': 'File changed externally'}]:
        messages = exchange('first', {'content': 'old'}) + [boundary] + exchange('second', UNCHANGED)
        assert compact_unchanged_reads(messages) == (messages, 0)


def test_errors_changed_content_and_malformed_pairs_are_preserved():
    for output in [{'error': 'permission denied'}, {**UNCHANGED, 'content': 'new source'},
                   {**UNCHANGED, 'path': 'another'}, {**UNCHANGED, 'dedup': 'true'}]:
        messages = exchange('first', {'content': 'old'}) + exchange('second', output)
        assert compact_unchanged_reads(messages) == (messages, 0)
    messages = exchange('first', {'content': 'old'}) + exchange('second', UNCHANGED)
    messages[-1]['tool_call_id'] = 'wrong'
    assert compact_unchanged_reads(messages) == (messages, 0)


def git_read(identity, context=20, output='same file', command=None):
    pair = exchange(identity, {'exit_code': 0, 'output': output}, {'command': command or
        f'cd /tmp/worktree && git show HEAD^:src/File.cs | grep -n "Method" -B {context} -A {context} | head -3000'})
    pair[0]['tool_calls'][0]['function']['name'] = 'terminal'
    return pair


def test_expanding_git_windows_with_identical_output_do_not_expand_context():
    messages = git_read('a') + git_read('b', 4000) + git_read('c', 8000)
    original = copy.deepcopy(messages)
    view, count = compact_unchanged_reads(messages)
    assert count == 2 and view[:2] == messages[:2] and len(view) == 3
    assert messages == original


def test_changed_git_output_or_intervening_mutation_is_retained():
    messages = git_read('a') + git_read('b', output='larger output')
    assert compact_unchanged_reads(messages) == (messages, 0)
    mutation = git_read('write', command='echo changed > src/File.cs')
    messages = git_read('a') + mutation + git_read('b')
    assert compact_unchanged_reads(messages) == (messages, 0)


def test_git_read_errors_substitution_and_model_reasoning_are_not_omitted():
    for command in ['cd /tmp/worktree && git show HEAD^:src/File.cs | grep -n "$(touch x)" -B 20 -A 20',
                    'cd /tmp/worktree && git show HEAD^:src/File.cs | grep -n Method -B 20 -A 20; touch x']:
        messages = git_read('a', command=command) + git_read('b', command=command)
        assert compact_unchanged_reads(messages) == (messages, 0)
    for field, value in [('exit_code', 1), ('truncated', True)]:
        repeated = git_read('b')
        result = json.loads(repeated[1]['content']); result[field] = value
        repeated[1]['content'] = json.dumps(result)
        messages = git_read('a') + repeated
        assert compact_unchanged_reads(messages) == (messages, 0)
    repeated = git_read('b'); repeated[0]['reasoning_content'] = 'A new observation'
    messages = git_read('a') + repeated
    assert compact_unchanged_reads(messages) == (messages, 0)


def test_pipeline_exit_zero_does_not_hide_git_failure():
    messages = git_read('a', output='fatal: invalid object name HEAD^') + git_read('b', output='fatal: invalid object name HEAD^')
    assert compact_unchanged_reads(messages) == (messages, 0)


def test_shell_alias_and_abbreviated_git_revision_keep_original_evidence():
    command = 'cd /tmp/worktree && git show b6c5527e:src/File.cs | grep -n "Method" -B 20 -A 30'
    first = git_read('a', command=command)
    second = git_read('b', command=command.replace('-B 20', '-B 2000'))
    for pair in (first, second):
        pair[0]['tool_calls'][0]['function']['name'] = 'shell'
    messages = first + second
    original = copy.deepcopy(messages)
    compacted, removed = compact_unchanged_reads(messages)
    assert removed == 1
    assert compacted[:2] == first
    assert messages == original


def test_shell_alias_never_compacts_mutations_failed_reads_or_different_content():
    command = 'cd /tmp/worktree && git show b6c5527e:src/File.cs | grep -n "Method" -B 20 -A 30'
    for variant in ('different', 'failure', 'mutation'):
        first = git_read('a', command=command)
        second = git_read('b', command=command, output='new' if variant == 'different' else 'same file')
        for pair in (first, second):
            pair[0]['tool_calls'][0]['function']['name'] = 'shell'
        if variant == 'failure':
            second[1]['content'] = json.dumps({'exit_code': 1, 'output': 'same file'})
        if variant == 'mutation':
            second[0]['tool_calls'][0]['function']['arguments'] = json.dumps({'command': command + ' && touch changed'})
        messages = first + second
        assert compact_unchanged_reads(messages) == (messages, 0)


def test_unchanged_file_read_keeps_assistant_reasoning():
    source = exchange('first', {'content': 'actual source'})
    repeated = exchange('second', UNCHANGED)
    repeated[0]['reasoning_content'] = 'The mutation can race with enumeration; inspect the writer next.'
    messages = source + repeated
    original = copy.deepcopy(messages)
    assert compact_unchanged_reads(messages) == (messages, 0)
    assert messages == original


def test_git_read_in_current_directory_compacts_identical_expanding_windows():
    command = 'git show HEAD^:src/File.cs | grep -n "Method" -B 1000 -A 15'
    messages = git_read('a', command=command) + git_read('b', command=command.replace('1000', '1200'))
    original = copy.deepcopy(messages)
    view, count = compact_unchanged_reads(messages)
    assert count == 1 and view[:2] == messages[:2]
    assert messages == original


def test_implicit_directory_reads_do_not_cross_directory_transitions():
    command = 'git show HEAD^:src/File.cs | grep -n "Method" -B 1000 -A 15'
    for boundary in (git_read('b', command='cd /another && '+command),
                     git_read('b', command='cd /another'),
                     git_read('b', command='git checkout other')):
        messages = git_read('a', command=command) + boundary + git_read('c', command=command)
        assert compact_unchanged_reads(messages) == (messages, 0)


def test_current_directory_read_keeps_new_content_errors_and_extra_commands():
    command = 'git show HEAD^:src/File.cs | grep -n "Method" -B 1000 -A 15'
    for second in (git_read('b', command=command, output='new content'),
                   git_read('b', command=command, output='fatal: bad revision'),
                   git_read('b', command=command+' && touch changed'),
                   git_read('b', command=command.replace('Method', '$(touch changed)'))):
        messages = git_read('a', command=command) + second
        assert compact_unchanged_reads(messages) == (messages, 0)
