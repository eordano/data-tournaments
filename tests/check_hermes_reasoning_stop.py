"""Reasoning-only provider stops must reach Hermes's bounded recovery ladder."""
import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
import agent.turn_final_response as installed

spec = importlib.util.spec_from_file_location(
    'agent.campaign_final_response', os.environ.get('HERMES_FINAL_RESPONSE_MODULE', installed.__file__))
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


class ReasoningStopTests(unittest.TestCase):
    def test_reasoning_stop_recovers_and_preserves_exhaustion(self):
        for outcome in ('continue', 'break', 'return'):
            with self.subTest(outcome=outcome):
                agent = Mock(valid_tool_names={'read_file', 'submit_investigation_report'})
                agent._extract_reasoning.return_value = 'Plan <tool_call>unexecuted markup</tool_call>'
                agent._has_content_after_think_block.side_effect = bool
                message = NS(content=None, tool_calls=[], reasoning_content='plan')
                messages = [{'role': 'user', 'content': 'Investigate and submit report'}]
                recovery = NS(action=outcome, final_response=None,
                              turn_exit_reason='empty_recovery', active_system_prompt='system',
                              preflight_compression_blocked=False, api_call_count=21,
                              result={'completed': False})
                with patch.object(m, 'recover_empty_response', return_value=recovery) as recover:
                    verdict = m.finish_text_response(
                        agent, assistant_message=message, response=NS(), finish_reason='stop',
                        messages=messages, api_messages=messages, conversation_history=[],
                        api_call_count=21, user_message='Investigate', active_system_prompt='system',
                        final_response='', _turn_exit_reason=None, _preflight_compression_blocked=False,
                        codex_ack_continuations=0, truncated_response_parts=[], length_continue_retries=0,
                        _pending_verification_response=None, _pending_verification_response_previewed=False,
                        effective_task_id='task')
                self.assertEqual(verdict.action, outcome)
                self.assertIsNone(verdict.final_response)
                self.assertTrue(agent._ephemeral_reasoning_off)
                self.assertEqual(recover.call_args.kwargs['final_response'], '')
                self.assertEqual(messages, [{'role':'user','content':'Investigate and submit report'}])
                agent._execute_tool_calls.assert_not_called()
                if outcome == 'return':
                    self.assertFalse(verdict.result['completed'])


if __name__ == '__main__':
    unittest.main()
