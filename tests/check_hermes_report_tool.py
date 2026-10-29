"""Test the exact patched handler without initializing Hermes providers."""
import ast
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

source = Path(os.environ['HERMES_REPORT_TOOL_SOURCE']).read_text()
names = {'_handle_submit_investigation_report', 'SUBMIT_INVESTIGATION_REPORT_SCHEMA'}
nodes = [n for n in ast.parse(source).body if
         isinstance(n, ast.FunctionDef) and n.name in names or
         isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in n.targets)]
assert len(nodes) == 2
namespace = {'os': os, 'json': json, 'tool_error': lambda message: {'error': message}}
exec(compile(ast.Module(body=nodes, type_ignores=[]), '<packaged-report-tool>', 'exec'), namespace)


class ReportToolTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"CAMPAIGN_WORKTREE_ROOT": "/trusted/worktree"})
        env.start()
        self.addCleanup(env.stop)
        self.writer = Mock(return_value={'verified': True})
        namespace['write_file_tool'] = self.writer
        self.call = namespace['_handle_submit_investigation_report']
        self.report = {'summary': 'Observed café', 'owner': 'unknown',
                       'evidence': ['source.cs:10'], 'checks': ['Read source; tests not run'],
                       'unresolved': ['Runtime reproduction needed']}

    def test_structured_fields_serialize_and_preserve_write_guards(self):
        self.assertEqual(self.call(self.report, task_id='task', session_id='session'), {'verified': True})
        kw = self.writer.call_args.kwargs
        self.assertEqual(kw['path'], '/trusted/worktree/.data-tournaments-investigation-v1.json')
        self.assertEqual(json.loads(kw['content']), self.report)
        self.assertEqual(kw['task_id'], 'task')
        self.assertEqual(kw['session_id'], 'session')
        self.assertFalse(kw['cross_profile'])

    def test_changed_terminal_directory_cannot_redirect_report(self):
        with patch.dict(os.environ, {"PWD": "/other", "TERMINAL_CWD": "/other"}), patch("os.getcwd", return_value="/other"):
            self.call(self.report)
        self.assertEqual(self.writer.call_args.kwargs["path"],
                         "/trusted/worktree/.data-tournaments-investigation-v1.json")

    def test_missing_or_relative_root_fails_closed(self):
        for root in ("", "relative"):
            with patch.dict(os.environ, {"CAMPAIGN_WORKTREE_ROOT": root}):
                self.assertIn("error", self.call(self.report))
        self.writer.assert_not_called()

    def test_invalid_fields_never_write(self):
        variants = [dict(self.report, path='/tmp/elsewhere'), dict(self.report, summary=' '),
                    dict(self.report, owner={}), dict(self.report, evidence=[]),
                    dict(self.report, checks=['same', ' same ']),
                    dict(self.report, unresolved=['x'] * 21), dict(self.report, summary='x'*4001)]
        for value in variants:
            with self.subTest(value=value):
                self.assertIn('error', self.call(value))
        self.writer.assert_not_called()

    def test_utf8_byte_limit(self):
        self.report['evidence'] = [str(i)+'é'*3998 for i in range(5)]
        self.assertIn('error', self.call(self.report))
        self.writer.assert_not_called()

    def test_underlying_write_refusal_is_preserved(self):
        self.writer.return_value = {'error': 'Read existing file before overwriting'}
        self.assertEqual(self.call(self.report), self.writer.return_value)

    def test_report_tool_is_direct_even_when_search_is_enabled(self):
        from tools.tool_search import classify_tools
        definition = {'type': 'function', 'function': namespace['SUBMIT_INVESTIGATION_REPORT_SCHEMA']}
        visible, deferred = classify_tools([definition], frozenset())
        self.assertEqual(visible, [definition])
        self.assertEqual(deferred, [])

    def test_schema_has_no_path_or_extra_fields(self):
        schema = namespace['SUBMIT_INVESTIGATION_REPORT_SCHEMA']['parameters']
        self.assertEqual(set(schema['properties']), set(self.report))
        self.assertEqual(set(schema['required']), set(self.report))
        self.assertFalse(schema['additionalProperties'])


if __name__ == '__main__':
    unittest.main()
