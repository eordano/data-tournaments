import json
from bin import pr_replay_run as replay


def test_blind_replay_forwards_only_local_inference(monkeypatch, tmp_path):
    monkeypatch.setattr(replay, '_trusted_sandbox_config', lambda value: value)
    task = {'problem_reports': [{'title': 'Error', 'report': 'Reproduction'}]}
    argv = replay.launch_arguments('/hermes', '/config', task, '/baseline.git', tmp_path)
    ports = [argv[i + 1] for i, value in enumerate(argv) if value == '--forward-host-loopback']
    assert ports == ['18444']
    assert '--disable-networking' in argv
    assert json.loads(argv[argv.index('--query') + 1]) == task
    assert argv[argv.index('--max-turns') + 1] == '180'
    assert argv[argv.index('--run-budget') + 1] == '7200'
    assert argv[argv.index('--toolsets') + 1] == 'terminal,file,todo'
    assert not any('RIG_CLIENT_TOKEN' in item or '18446' in item for item in argv)


def test_harness_ablation_is_explicit_and_does_not_change_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(replay, '_trusted_sandbox_config', lambda value: value)
    argv = replay.launch_arguments('/hermes', '/config', {}, '/baseline.git', tmp_path, 'terminal,todo', 'high')
    assert argv[argv.index('--toolsets') + 1] == 'terminal,todo'
    assert argv[argv.index('--reasoning') + 1] == 'high'
    assert argv.count('--forward-host-loopback') == 1
    assert argv[argv.index('--forward-host-loopback') + 1] == '18444'


def test_operator_problem_preserves_provenance_and_ci_scope():
    task = replay.operator_task('case', {'schema': 'operator-replay-problem-v1',
        'title': 'Missing links', 'problem': 'Windows download link is absent.',
        'write_scope': ['.github/workflows/pr-comment-artifact-url.yml']})
    assert task['problem_provenance'] == 'operator-authored historical replay'
    assert task['write_scope'] == ['.github/workflows/pr-comment-artifact-url.yml']
    assert 'If Unity is unavailable' not in task['instructions']
    assert 'Do not commit, push' in task['instructions']
    import pytest
    for path in ('../secret', '/etc/passwd', ':(top)*', 'a/*', 'a/../b', 'a\\b', '-x'):
        with pytest.raises(ValueError, match='scope'):
            replay.operator_task('case', {'schema': 'operator-replay-problem-v1',
                'title': 'Missing links', 'problem': 'Bug', 'write_scope': [path]})


def test_isolated_relay_changes_only_forwarded_inference_port(monkeypatch, tmp_path):
    import pytest
    monkeypatch.setattr(replay, '_trusted_sandbox_config', lambda value: value)
    argv = replay.launch_arguments('/hermes', '/config', {}, '/git', tmp_path, relay_port=18454)
    assert argv[argv.index('--forward-host-loopback') + 1] == '18454'
    assert argv.count('--forward-host-loopback') == 1
    assert 'LM_BASE_URL=http://10.0.2.100:18454/v1' in argv
    assert '--disable-networking' in argv
    for value in (0, 80, 65536, True, '18454'):
        with pytest.raises(ValueError, match='relay port'):
            replay.launch_arguments('/hermes', '/config', {}, '/git', tmp_path, relay_port=value)


def test_candidate_capture_retains_and_rejects_out_of_scope_rename(tmp_path):
    import os
    import subprocess
    repo = tmp_path / 'repo'
    repo.mkdir()
    env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_SYSTEM='/dev/null',
               GIT_AUTHOR_NAME='Test', GIT_AUTHOR_EMAIL='test@example.invalid',
               GIT_COMMITTER_NAME='Test', GIT_COMMITTER_EMAIL='test@example.invalid')
    git = ['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null']
    def run(*args):
        return subprocess.check_output(git + list(args), env=env, stderr=subprocess.DEVNULL)
    run('init')
    (repo/'allowed').mkdir()
    (repo/'outside.txt').write_text('original\n')
    (repo/'allowed/file.txt').write_text('before\n')
    run('add', '.'); run('commit', '-m', 'base')
    (repo/'outside.txt').rename(repo/'allowed/moved.txt')
    (repo/'allowed/file.txt').write_text('after\n')
    (repo/'new-outside.txt').write_text('untracked change\n')
    patch, outside = replay.capture_candidate(git, repo, ['allowed/'], env)
    assert outside == ['new-outside.txt', 'outside.txt']
    assert b'untracked change' in patch and b'after' in patch
    run('reset', '--hard', 'HEAD'); run('clean', '-fd')
    (repo/'allowed/file.txt').write_text('only permitted edit\n')
    patch, outside = replay.capture_candidate(git, repo, ['allowed/file.txt'], env)
    assert outside == [] and b'only permitted edit' in patch
