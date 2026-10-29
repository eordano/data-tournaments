"""Exercise the packaged controller with interleaved reads and real mutations."""
import importlib.util
import json
import os
import sys
import unittest

spec = importlib.util.spec_from_file_location('campaign_guardrails_under_test', os.environ['HERMES_GUARDRAILS_SOURCE'])
guardrails = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = guardrails
spec.loader.exec_module(guardrails)


class ReadOnlyTerminalTests(unittest.TestCase):
    def controller(self):
        return guardrails.ToolCallGuardrailController(guardrails.ToolCallGuardrailConfig(hard_stop_enabled=True))

    def test_interleaved_git_and_find_replays_are_bounded(self):
        controller = self.controller()
        result = json.dumps({'output': 'unchanged source', 'exit_code': 0})
        for _ in range(5):
            for command in ('git show HEAD:source.cs', 'find . -name source.cs'):
                self.assertFalse(controller.before_call('terminal', {'command': command}).should_halt)
                controller.after_call('terminal', {'command': command}, result)
        decision = controller.before_call('terminal', {'command': 'git show HEAD:source.cs'})
        self.assertTrue(decision.should_halt)
        self.assertEqual(decision.code, 'idempotent_no_progress_block')

    def test_changed_observations_restart_the_read_count(self):
        controller = self.controller()
        args = {'command': 'git diff'}
        for i in range(20):
            self.assertFalse(controller.before_call('terminal', args).should_halt)
            controller.after_call('terminal', args, json.dumps({'output': str(i), 'exit_code': 0}))

    def test_read_only_timing_noise_is_not_new_evidence(self):
        controller = self.controller()
        args = {'command': 'git show HEAD:source.cs'}
        for duration in range(5):
            controller.after_call('terminal', args, json.dumps({'output': 'same', 'exit_code': 0, 'duration': duration}))
        self.assertTrue(controller.before_call('terminal', args).should_halt)

    def test_unknown_terminal_commands_keep_existing_semantics(self):
        controller = self.controller()
        args = {'command': 'python3 benchmark.py'}
        for duration in range(20):
            self.assertFalse(controller.before_call('terminal', args).should_halt)
            controller.after_call('terminal', args, json.dumps({'output': 'same', 'exit_code': 0, 'duration': duration}))

    def test_successful_edit_permits_a_new_read(self):
        controller = self.controller()
        args = {'command': 'git diff'}
        for _ in range(5):
            controller.after_call('terminal', args, '{"output":"same","exit_code":0}')
        controller.after_call('patch', {'path': 'source.cs'}, '{"success":true}', failed=False)
        self.assertFalse(controller.before_call('terminal', args).should_halt)

    def test_reads_do_not_reset_identical_failure_counts(self):
        controller = self.controller()
        args = {'path': 'missing.cs'}
        for _ in range(5):
            controller.after_call('read_file', args, '{"error":"missing"}', failed=True)
            controller.after_call('terminal', {'command': 'git status'}, '{"output":"clean","exit_code":0}')
        self.assertTrue(controller.before_call('read_file', args).should_halt)

    def test_shell_mutations_pollers_and_unknown_commands_are_not_classified_read_only(self):
        commands = ['git show HEAD > file', 'git show HEAD; touch file', 'git show $(touch file)',
                    'git log --output=file', 'git log --out=file', 'git grep -Oeditor word',
                    'git -c alias.x=anything x', 'find . -delete', 'find . -exec touch file ;',
                    'find . -fprint output', 'python3 script.py', 'sleep 1', 'git commit -am fix',
                    'git diff | tee file', 'git show `command`', 'git show HEAD\ngit reset --hard',
                    'head file || touch output', 'echo hi && touch output', 'grep x file &',
                    'find . | xargs sh', 'git diff 2>/dev/null-output', "git show HEAD | sed -n '1w output'"]
        for command in commands:
            with self.subTest(command=command):
                self.assertFalse(guardrails.is_read_only_terminal('terminal', {'command': command}))
        self.assertFalse(guardrails.is_read_only_terminal('process_manage', {'command': 'git show HEAD'}))
        self.assertFalse(guardrails.is_read_only_terminal('terminal', {'command': 'git diff', 'background': True}))

    def test_observed_read_only_pipelines_and_chains_are_classified(self):
        for command in ("git show HEAD:source.cs | sed -n '33p'",
                        'find . -name "*.cs" | xargs grep -l "Feed" 2>/dev/null || echo "No tests"',
                        "git show HEAD:source.cs | sed -n '30,35p' && echo '---' && git diff",
                        'git show HEAD:source.cs | grep -n field | head -20'):
            with self.subTest(command=command):
                self.assertTrue(guardrails.is_read_only_terminal('terminal', {'command': command}))


if __name__ == '__main__':
    unittest.main()
