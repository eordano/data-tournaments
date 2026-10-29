"""Exercise actual tool-round state transfer and the unchanged continuation ceiling."""
import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import agent.turn_tool_round as installed
from agent.conversation_loop import _run_phase
from agent.turn_truncation import _continue_text

spec = importlib.util.spec_from_file_location(
    'agent.campaign_tool_round', os.environ.get('HERMES_TOOL_ROUND_MODULE', installed.__file__))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


class ContinuationTests(unittest.TestCase):
    def make(self):
        a = Mock(quiet_mode=True, verbose_logging=False, stream_delta_callback=None,
                 _incremental_persistence_failed=False, _tool_guardrail_halt_decision=None,
                 _last_persistence_error_cause=None, valid_tool_names={'read_file'})
        a._cap_delegate_task_calls.side_effect = lambda calls: calls
        a._deduplicate_tool_calls.side_effect = lambda calls: calls
        a._flush_messages_to_session_db.return_value = True
        call = NS(id='read-1', function=NS(name='read_file', arguments='{}'))
        messages = [{'role': 'user', 'content': 'Investigate'},
                    {'role': 'user', 'content': 'Continue', '_length_continuation_nudge': True}]
        def execute(message, history, *args):
            history.append({'role': 'tool', 'tool_call_id': 'read-1', 'content': 'source evidence'})
        a._execute_tool_calls.side_effect = execute
        state = NS(assistant_message=NS(tool_calls=[call], content='Read source'),
                   finish_reason='tool_calls', messages=messages, conversation_history=[],
                   api_call_count=8, effective_task_id='task', user_message='Investigate',
                   system_message='system', active_system_prompt='system', compression_attempts=0,
                   max_compression_attempts=3, final_response='', failed=False, _turn_exit_reason=None,
                   truncated_tool_call_retries=2, current_turn_user_idx=0, length_continue_retries=3,
                   truncated_response_parts=['old incomplete response'])
        return a, state

    def run_round(self, a, s, validation='fallthrough'):
        def compress(agent, **kw):
            return NS(messages=kw['messages'], active_system_prompt=kw['active_system_prompt'],
                      conversation_history=kw['conversation_history'], compression_attempts=0,
                      final_response='', turn_exit_reason=None, end_turn=False,
                      current_turn_user_idx=kw['current_turn_user_idx'])
        with patch.object(m, 'validate_tool_calls', return_value=NS(action=validation, result=None, mixed_invalid_batch=False)), \
             patch.object(m, 'stage_tool_call_message', return_value=({'role':'assistant', 'tool_calls':[{'id':'read-1'}]}, False)), \
             patch.object(m, 'compress_after_tool_results', side_effect=compress):
            return _run_phase(m.run_tool_round, a, s)

    def test_completed_tool_round_resets_text_chain_and_keeps_transcript(self):
        a, s = self.make()
        self.assertEqual(self.run_round(a, s).action, 'continue')
        self.assertEqual(s.length_continue_retries, 0)
        self.assertEqual(s.truncated_response_parts, [])
        self.assertEqual(s.truncated_tool_call_retries, 0)
        self.assertTrue(s.messages[1]['_length_continuation_nudge'])
        self.assertEqual(s.messages[-1]['content'], 'source evidence')
        a._execute_tool_calls.assert_called_once()
        a.iteration_budget.refund.assert_not_called()

    def test_independent_truncations_do_not_accumulate_across_tool_rounds(self):
        a, s = self.make()
        for _ in range(6):
            s.length_continue_retries += 1
            s.truncated_response_parts = ['partial']
            self.run_round(a, s)
            self.assertEqual(s.length_continue_retries, 0)
            self.assertEqual(s.truncated_response_parts, [])

    def test_invalid_tool_response_does_not_reset(self):
        a, s = self.make()
        self.assertEqual(self.run_round(a, s, 'continue').action, 'continue')
        self.assertEqual(s.length_continue_retries, 3)
        a._execute_tool_calls.assert_not_called()

    def test_persistence_failure_does_not_reset_or_execute(self):
        a, s = self.make()
        a._flush_messages_to_session_db.return_value = False
        self.assertEqual(self.run_round(a, s).action, 'break')
        self.assertEqual(s.length_continue_retries, 3)
        self.assertTrue(s.failed)
        a._execute_tool_calls.assert_not_called()

    def test_guardrail_halt_does_not_reset(self):
        a, s = self.make()
        a._tool_guardrail_halt_decision = NS(tool_name='read_file', code='blocked')
        a._toolguard_controlled_halt_response.return_value = 'Blocked'
        self.assertEqual(self.run_round(a, s).action, 'break')
        self.assertEqual(s.length_continue_retries, 3)
        self.assertEqual(s._turn_exit_reason, 'guardrail_halt')

    def test_four_consecutive_truncations_still_end_turn(self):
        a = Mock(log_prefix='')
        a._strip_think_blocks.side_effect = lambda text: text
        st = NS(agent=a, messages=[], length_continue_retries=0, is_stub=False,
                window_filled=None, response=NS(), truncated_response_parts=[],
                current_turn_user_idx=None, done=Mock(return_value='retry'),
                end_turn=Mock(return_value='stop'))
        retry = NS(restart_with_length_continuation=False)
        for _ in range(3):
            self.assertEqual(_continue_text(st, retry, NS(content=None)), 'retry')
        self.assertEqual(_continue_text(st, retry, NS(content=None)), 'stop')
        self.assertEqual(st.length_continue_retries, 4)
        self.assertIn('4 continuation attempts', st.end_turn.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
