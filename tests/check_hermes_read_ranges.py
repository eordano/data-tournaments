"""Exercise the packaged read handler without initializing model providers."""
import ast
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

source = Path(os.environ['HERMES_READ_TOOL_SOURCE']).read_text()
names = {'_handle_read_file', 'READ_FILE_SCHEMA'}
nodes = [node for node in ast.parse(source).body if
         isinstance(node, ast.FunctionDef) and node.name in names or
         isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets)]
assert len(nodes) == 2
namespace = {'DEFAULT_READ_LIMIT': 2000, 'tool_error': lambda message: {'error': message}}
exec(compile(ast.Module(body=nodes, type_ignores=[]), '<packaged-read-handler>', 'exec'), namespace)


class ReadRangeTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock(return_value={'content': 'requested region'})
        namespace['read_file_tool'] = self.reader
        self.call = namespace['_handle_read_file']

    def test_inclusive_range_does_not_silently_read_the_default_page(self):
        self.call({'path': 'source.cs', 'start_line': 11, 'end_line': 20}, task_id='task')
        self.reader.assert_called_once_with(path='source.cs', offset=11, limit=10, task_id='task')

    def test_offset_with_inclusive_end_and_single_line(self):
        for args, expected in [({'offset': 11, 'end_line': 20}, (11, 10)),
                               ({'start_line': 20, 'end_line': 20}, (20, 1)),
                               ({'end_line': 20}, (1, 20)),
                               ({'start_line': 11, 'limit': 10}, (11, 10))]:
            with self.subTest(args=args):
                self.call({'path': 'source.cs', **args})
                self.assertEqual(self.reader.call_args.kwargs['offset'], expected[0])
                self.assertEqual(self.reader.call_args.kwargs['limit'], expected[1])

    def test_default_page_is_bounded_and_explicit_ranges_are_preserved(self):
        self.call({'path': 'source.cs', 'offset': 11, 'limit': 10})
        self.reader.assert_called_with(path='source.cs', offset=11, limit=10, task_id='default')
        self.call({'path': 'source.cs'})
        self.reader.assert_called_with(path='source.cs', offset=1, limit=200, task_id='default')
        self.call({'path': 'source.cs', 'limit': 2000})
        self.reader.assert_called_with(path='source.cs', offset=1, limit=2000, task_id='default')
        self.call({'path': 'source.cs', 'offset': 11, 'start_line': 11, 'limit': 10, 'end_line': 20})
        self.reader.assert_called_with(path='source.cs', offset=11, limit=10, task_id='default')

    def test_invalid_or_ambiguous_arguments_never_read(self):
        invalid = [None, [], {}, {'path': ''}, {'path': 4}, {'path': 'source.cs', 'start': 4}]
        invalid += [{'path': 'source.cs', **args} for args in [
            {'start_line': 0}, {'limit': -1}, {'offset': True}, {'end_line': None},
            {'offset': '11'}, {'limit': 1.5}, {'start_line': 20, 'end_line': 19},
            {'offset': 11, 'start_line': 12}, {'start_line': 11, 'end_line': 20, 'limit': 20}]]
        for args in invalid:
            with self.subTest(args=args):
                self.assertIn('error', self.call(args))
        self.reader.assert_not_called()

    def test_alias_range_has_a_distinct_cache_identity(self):
        seen = set()
        def read(**kwargs):
            key = (kwargs['path'], kwargs['offset'], kwargs['limit'])
            if key in seen:
                return {'error': 'unchanged region'}
            seen.add(key)
            return {'content': 'requested region'}
        self.reader.side_effect = read
        self.call({'path': 'source.cs'})
        self.assertIn('content', self.call({'path': 'source.cs', 'start_line': 11, 'end_line': 20}))
        self.assertIn('error', self.call({'path': 'source.cs', 'offset': 11, 'limit': 10}))

    def test_existing_file_guards_and_output_caps_remain_in_the_file_tool(self):
        self.reader.return_value = {'error': 'read denied by existing file guard'}
        self.assertEqual(self.call({'path': 'protected', 'start_line': 1, 'end_line': 9999}), self.reader.return_value)
        self.reader.assert_called_once_with(path='protected', offset=1, limit=9999, task_id='default')

    def test_schema_advertises_aliases_and_rejects_unknown_fields(self):
        schema = namespace['READ_FILE_SCHEMA']['parameters']
        self.assertEqual(set(schema['properties']), {'path', 'offset', 'limit', 'start_line', 'end_line'})
        self.assertEqual(schema['required'], ['path'])
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['properties']['limit']['default'], 200)


@unittest.skipUnless(os.environ.get('HERMES_REAL_FILE_TOOLS') == '1', 'requires packaged Hermes environment')
class PackagedFileReadTests(unittest.TestCase):
    def test_default_pages_can_be_followed_without_losing_lines(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HERMES_HOME': tmp + '/home'}):
            from tools import file_tools
            path = Path(tmp) / 'large.cs'
            path.write_text(''.join(f'item-{i:04d}\n' for i in range(1, 451)))
            offset = 1
            contents = []
            while offset is not None:
                result = json.loads(file_tools._handle_read_file(
                    {'path': str(path), 'offset': offset}, task_id='page-regression'))
                self.assertNotIn('error', result)
                contents.append(result['content'])
                next_offset = result.get('next_offset')
                if next_offset is not None:
                    self.assertGreater(next_offset, offset)
                offset = next_offset
            self.assertEqual(len(contents), 3)
            self.assertNotIn('item-0201', contents[0])
            for i in range(1, 451):
                self.assertEqual('\n'.join(contents).count(f'item-{i:04d}'), 1)

    def test_partial_alias_read_uses_real_file_and_cache_guards(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HERMES_HOME': tmp + '/home'}):
            from tools import file_tools
            self.assertEqual(Path(file_tools.__file__).resolve(), Path(os.environ['HERMES_READ_TOOL_SOURCE']).resolve())
            path = Path(tmp) / 'source.cs'
            path.write_text(''.join(f'item-{i}\n' for i in range(1, 51)))
            call = file_tools._handle_read_file
            first = json.loads(call({'path': str(path)}, task_id='range-regression'))
            self.assertIn('item-50', first['content'])
            region = json.loads(call({'path': str(path), 'start_line': 11, 'end_line': 20}, task_id='range-regression'))
            self.assertIn('item-11', region['content'])
            self.assertIn('item-20', region['content'])
            self.assertNotIn('item-10', region['content'])
            self.assertNotIn('item-21', region['content'])
            repeated = json.loads(call({'path': str(path), 'offset': 11, 'limit': 10}, task_id='range-regression'))
            self.assertTrue(repeated['dedup'])


if __name__ == '__main__':
    unittest.main()
