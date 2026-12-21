"""Check tool-name compatibility against the packaged Hermes implementation."""
import ast
import os
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
import sys
from unittest.mock import Mock, patch

source = Path(os.environ['HERMES_RUNTIME_HELPERS_SOURCE']).read_text()
nodes = [node for node in ast.parse(source).body
         if isinstance(node, ast.FunctionDef) and node.name == 'repair_tool_call']
assert len(nodes) == 1
namespace = {'re': re}
exec(compile(ast.Module(body=nodes, type_ignores=[]), '<packaged-tool-repair>', 'exec'), namespace)
repair = namespace['repair_tool_call']


class TerminalAliasTests(unittest.TestCase):
    def test_observed_shell_call_resolves_to_enabled_terminal(self):
        agent = SimpleNamespace(valid_tool_names={'terminal', 'read_file', 'write_file'})
        self.assertEqual(repair(agent, 'shell'), 'terminal')

    def test_alias_cannot_enable_terminal(self):
        for names in (set(), {'read_file'}, {'browser_navigate', 'write_file'}):
            with self.subTest(names=names):
                self.assertIsNone(repair(SimpleNamespace(valid_tool_names=names), 'shell'))

    def test_real_shell_tool_takes_precedence(self):
        self.assertEqual(repair(SimpleNamespace(valid_tool_names={'shell', 'terminal'}), 'shell'), 'shell')

    def test_existing_spelling_repairs_survive(self):
        agent = SimpleNamespace(valid_tool_names={'terminal', 'read_file'})
        for name, expected in [('Terminal', 'terminal'), ('read file', 'read_file'), ('terminal_tool', 'terminal')]:
            self.assertEqual(repair(agent, name), expected)

    def test_other_command_names_do_not_gain_aliases(self):
        agent = SimpleNamespace(valid_tool_names={'terminal'})
        for name in ('bash', 'exec', 'shell_exec', 'shell sudo', ''):
            with self.subTest(name=name):
                self.assertIsNone(repair(agent, name))


class ValidationPathTests(unittest.TestCase):
    def test_alias_uses_normal_validation_and_records_repair(self):
        validation_path = Path(os.environ['HERMES_RUNTIME_HELPERS_SOURCE']).with_name('turn_tool_validation.py')
        tree = ast.parse(validation_path.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'validate_tool_calls')
        scope = {**vars(__import__('agent.turn_tool_validation', fromlist=['validate_tool_calls'])),
                 'ToolValidationVerdict': lambda **values: SimpleNamespace(**values),
                 'json': __import__('json'), '_partial_exit': lambda *args: {'failed': True},
                 'site_copy': lambda value: value,
                 'FINISH_REASON_LENGTH': __import__('hermes_constants').FINISH_REASON_LENGTH}
        future = ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[future, function], type_ignores=[])), '<packaged-validation>', 'exec'), scope)
        for arguments, action in [('{"command":"git status"}', 'ok'), ('{"command":', 'return')]:
            with self.subTest(arguments=arguments):
                call = SimpleNamespace(id='original-id', function=SimpleNamespace(name='shell', arguments=arguments))
                agent = SimpleNamespace(valid_tool_names={'terminal'}, _uniquify_tool_call_ids=Mock(),
                    _vprint=Mock(), _cleanup_task_resources=Mock(), log_prefix='', _invalid_tool_retries=0)
                agent._repair_tool_call = lambda name: repair(agent, name)
                module = SimpleNamespace(_invalid_tool_name_error_content=Mock())
                with patch.dict(sys.modules, {'agent.conversation_loop': module}):
                    verdict = scope['validate_tool_calls'](agent, SimpleNamespace(tool_calls=[call]),
                        'tool_calls', messages=[], conversation_history=[], api_call_count=1,
                        effective_task_id='test')
                self.assertEqual(verdict.action, action)
                self.assertEqual(call.function.name, 'terminal')
                self.assertEqual(call.function.arguments, arguments)
                self.assertEqual(call.id, 'original-id')
                self.assertIn("'shell' -> 'terminal'", agent._vprint.call_args_list[0].args[0])
                module._invalid_tool_name_error_content.assert_not_called()


if __name__ == '__main__':
    unittest.main()
