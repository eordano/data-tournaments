"""Run a blind historical bug replay, retaining evidence without admitting training data."""
import argparse
import base64
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import time

from bin import guest_git
from bin.branch_author import _capture_worktree_git
from bin.campaign_vm_agent import _trusted_sandbox_config, _LAUNCHER_ENV_ALLOWLIST, _CampaignOutputGuard
from bin.process_stream import run_with_live_output, MAX_AGENT_LIVE_BYTES
from bin.pr_replay_corpus import agent_task
from bin.pr_replay_fixture import reference_controls
from bin.pr_replay_feedback import feedback_from_native


def command(argv, **kwargs):
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=600, **kwargs).stdout


def launch_arguments(executable, config, task, frozen, worktree, toolsets="terminal,file,todo", reasoning="low", relay_port=18444):
    if type(relay_port) is not int or not 1024 <= relay_port <= 65535:
        raise ValueError('Replay relay port must be an unprivileged local port')
    config = _trusted_sandbox_config(config)
    env = {**guest_git.environment(frozen, worktree),
           'LM_BASE_URL': f'http://10.0.2.100:{relay_port}/v1', 'LM_API_KEY': 'blind-replay-local',
           'HERMES_MAX_TOKENS': '65536', 'HERMES_INTERACTIVE': '0',
           'HTTP_PROXY': '', 'HTTPS_PROXY': '', 'ALL_PROXY': '',
           'http_proxy': '', 'https_proxy': '', 'all_proxy': '', 'NO_PROXY': '*', 'no_proxy': '*',
           'PIP_NO_INDEX': '1', 'UV_OFFLINE': '1', 'CARGO_NET_OFFLINE': 'true',
           'NPM_CONFIG_OFFLINE': 'true', 'npm_config_offline': 'true'}
    argv = [executable, '--backend', 'microvm', '--sandbox-config', config,
            '--disable-networking', '--allow-host', '10.0.2.100', '--forward-host-loopback', str(relay_port)]
    for key, value in env.items():
        argv.extend(['--env', f'{key}={value}'])
    return argv + ['chat', '--query', json.dumps(task), '--oneshot', '--toolsets', toolsets,
                   '--verbose', '--provider', 'lmstudio', '--model', 'llm-default', '--reasoning', reasoning,
                   '--max-turns', '180', '--run-budget', '7200', '--source', 'blind-pr-replay']


def capture_candidate(compare, worktree, scope, env):
    command(compare + ['--literal-pathspecs', 'add', '-A', '--', '.'],
            cwd=worktree, env=env)
    names = command(compare + ['diff', '--cached', '--name-only', '--no-renames', '-z', 'HEAD'],
                    cwd=worktree, env=env).decode().split('\0')
    outside = sorted(path for path in names if path and not any(
        path == allowed or (allowed.endswith('/') and path.startswith(allowed))
        for allowed in scope))
    patch = command(compare + ['diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', 'HEAD'],
                    cwd=worktree, env=env)
    return patch, outside


def operator_task(case_id, spec):
    if (spec.get('schema') != 'operator-replay-problem-v1'
            or not isinstance(spec.get('title'), str) or not spec['title'].strip()
            or not isinstance(spec.get('problem'), str) or not spec['problem'].strip()
            or len(spec['title']) > 500 or len(spec['problem']) > 8000):
        raise ValueError('Explicit bounded operator problem required')
    scope = spec.get('write_scope')
    if (not isinstance(scope, list) or not 1 <= len(scope) <= 10
            or any(not isinstance(path, str) or not path or path.startswith(('/', '-', ':'))
                   or any(part in ('', '.', '..') for part in path.split('/'))
                   or any(char in path for char in '\\*?[]\n\r\0') for path in scope)):
        raise ValueError('Literal relative write scope required')
    task = agent_task(case_id, [{'title': spec['title'], 'body': spec['problem']}])
    task.update(write_scope=scope, problem_provenance='operator-authored historical replay')
    task['instructions'] = task['instructions'].replace(
        'If Unity is unavailable locally, add the regression test and clearly report that native execution is pending; do not claim it passed.',
        'Run locally available checks relevant to this task. Report unavailable verification honestly; do not claim it passed.')
    return task


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('mirror', 'inventory', 'output', 'executable', 'sandbox-config'):
        p.add_argument('--' + name, required=True)
    problem = p.add_mutually_exclusive_group(required=True)
    problem.add_argument('--issue')
    problem.add_argument('--problem-spec', type=Path)
    p.add_argument('--relay-port', type=int, default=18444)
    p.add_argument('--pr', type=int, required=True)
    p.add_argument('--verification-feedback', type=Path)
    p.add_argument('--user', default='data-tournaments-worker')
    p.add_argument('--reasoning', choices=('low', 'medium', 'high'), default='low')
    p.add_argument('--toolsets', choices=('terminal,file,todo', 'terminal,todo'), default='terminal,file,todo')
    a = p.parse_args()
    for binary in ('git', 'nix-store', 'runuser', 'env', 'chown'):
        if not shutil.which(binary):
            raise ValueError(f'Required launcher binary is absent from PATH: {binary}')
    os.umask(0o077)
    root = Path(a.output).resolve()
    root.mkdir(exist_ok=False)
    account = pwd.getpwnam(a.user)
    root.chmod(0o711)
    row = next(r for r in json.loads(Path(a.inventory).read_text()) if r['number'] == a.pr)
    if row['disposition'] != 'candidate_needs_problem_and_baseline_review':
        raise ValueError('Only screened standalone candidates can run')
    problem_path = a.problem_spec or Path(a.issue)
    problem_raw = problem_path.read_bytes()
    problem_doc = json.loads(problem_raw)
    if a.problem_spec:
        task = operator_task('replay-' + root.name, problem_doc)
    else:
        if problem_doc['number'] not in row['reference_numbers']:
            raise ValueError('Problem report must be referenced by the screened PR')
        task = agent_task('replay-' + root.name, [problem_doc])
    git = ['git', '-c', f'safe.directory={a.mirror}', '-c', 'core.hooksPath=/dev/null',
           f'--git-dir={a.mirror}']
    base = command(git + ['merge-base', row['base_tip'], row['reference_head']]).decode().strip()
    if base == row['reference_head']:
        raise ValueError('Reference is already contained in baseline')
    feedback_digest = None
    if a.verification_feedback:
        raw_feedback = a.verification_feedback.read_bytes()
        feedback = json.loads(raw_feedback)
        if feedback.get('schema') != 'native-replay-feedback-v1' or feedback.get('base_sha') != base:
            raise ValueError('Verification feedback belongs to a different baseline')
        controls = reference_controls(a.mirror, base, row['reference_head'], row['reference_test_paths'],
                                      feedback.get('local_package_locations'))
        tree = command(git + ['rev-parse', feedback['fixture_sha']+'^{tree}']).decode().strip()
        if tree != controls['trees']['baseline']:
            raise ValueError('Feedback fixture contains changes beyond withheld tests and local dependencies')
        verified = feedback_from_native(base, feedback['fixture_sha'], feedback['receipt'],
                                        base64.b64decode(feedback['xml_base64'], validate=True))
        task['verification_feedback'] = verified['agent_feedback']
        feedback_digest = hashlib.sha256(raw_feedback).hexdigest()
    prompt = json.dumps(task).encode()
    (root / 'task.json').write_bytes(prompt)
    worktree = root / 'repo'
    baseline_env = {**os.environ, 'GIT_LFS_SKIP_SMUDGE': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_CONFIG_SYSTEM': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    command(git + ['worktree', 'add', '--detach', str(worktree), base], env=baseline_env)
    control = _capture_worktree_git(worktree)
    manifest = {'schema': 'blind-pr-replay-run-v1', 'reference_pr': a.pr, 'base_sha': base,
                'mode': 'native-feedback' if feedback_digest else ('operator-problem' if a.problem_spec else 'blind'), 'feedback_sha256': feedback_digest,
                'reference_head': row['reference_head'], 'prompt_sha256': hashlib.sha256(prompt).hexdigest(),
                'reference_diff_sha256': row['reference_diff_sha256'], 'training_eligible': False,
                'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                'problem_report_sha256': hashlib.sha256(problem_raw).hexdigest(),
                'executable': str(Path(a.executable).resolve()),
                'started_unix': time.time(), 'state': 'preparing', 'max_turns': 180, 'budget_seconds': 7200, 'toolsets': a.toolsets, 'reasoning': a.reasoning, 'relay_port': a.relay_port}
    def save():
        (root / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    save()
    with ExitStack() as resources:
        snapshot = resources.enter_context(guest_git.snapshot(control))
        frozen = resources.enter_context(guest_git.freeze(snapshot))
        probe = subprocess.run(['git', f'--git-dir={frozen}', 'cat-file', '-e', row['reference_head']],
                               capture_output=True, timeout=30)
        if probe.returncode == 0:
            raise ValueError('Historical solution is visible in guest Git')
        private_git = root / 'comparison.git'
        shutil.copytree(snapshot, private_git)
        (worktree / '.git').unlink()
        command(['chown', '-R', f'{account.pw_uid}:{account.pw_gid}', str(worktree)])
        worktree.chmod(0o700)
        argv = launch_arguments(a.executable, a.sandbox_config, task, frozen, worktree, a.toolsets, a.reasoning, a.relay_port)
        env = {k: v for k, v in os.environ.items() if k in _LAUNCHER_ENV_ALLOWLIST}
        home = root / 'home'
        home.mkdir(mode=0o700)
        os.chown(home, account.pw_uid, account.pw_gid)
        env.update(HOME=str(home), USER=a.user, LOGNAME=a.user)
        manifest.update(state='authoring', guest_git=str(frozen), reference_visible=False)
        save()
        guard = _CampaignOutputGuard()
        with (root / 'trajectory.log').open('w') as log:
            code, _, timed_out = run_with_live_output(
                ['runuser', '-u', a.user, '--', 'env', 'HOME=' + str(home), *argv],
                cwd=worktree, env=env, timeout=7500, stream=log,
                live_limit_bytes=MAX_AGENT_LIVE_BYTES, stop_when=guard)
        manifest.update(loop_stop=guard.reason, timed_out=timed_out,
                        response_ids=guard.response_ids)
        compare = ['git', '-c', f'safe.directory={worktree}', f'--git-dir={private_git}',
                   f'--work-tree={worktree}', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']
        patch, outside = capture_candidate(compare, worktree, task['write_scope'], baseline_env)
        (root / 'candidate.diff').write_bytes(patch)
        status = command(compare + ['status', '--porcelain=v1', '--untracked-files=all'], env=baseline_env)
        (root / 'status.txt').write_bytes(status)
        manifest.update(out_of_scope_paths=outside, write_scope=task['write_scope'],
                        state='scope_violation' if outside else 'awaiting_verification' if patch else (('attempt_failed' if guard.response_ids else 'harness_failed') if code else 'no_changes'), exit_code=code,
                        finished_unix=time.time(), candidate_diff_sha256=hashlib.sha256(patch).hexdigest(),
                        candidate_bytes=len(patch), trajectory_sha256=hashlib.sha256((root / 'trajectory.log').read_bytes()).hexdigest())
        save()
    print(json.dumps(manifest))


if __name__ == '__main__':
    main()
