import hashlib
import json

import pytest

from bin.evaluate_local_decisions import recorded_cases


def test_recorded_observations_preserve_unlabelled_cases_and_corpus_identity(tmp_path):
    row = {'id': 'turn-7', 'observation': 'Compiler still running',
           'work_order_id': 'wo-1', 'trace_id': 'trace-1', 'evidence_sha256': 'a' * 64}
    path = tmp_path / 'cases.jsonl'
    path.write_text(json.dumps(row) + '\n')
    rows, digest = recorded_cases(path)
    assert rows == [row]
    assert rows[0].get('expected') is None
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize('change', [
    {'trace_id': ''}, {'evidence_sha256': 'unknown'}, {'expected': 'execute_shell'},
    {'observation': 'x' * 16001},
])
def test_invalid_recorded_observations_fail_before_model_call(tmp_path, change):
    row = {'id': 'turn-7', 'observation': 'Compiler still running',
           'work_order_id': 'wo-1', 'trace_id': 'trace-1', 'evidence_sha256': 'a' * 64}
    path = tmp_path / 'cases.jsonl'
    path.write_text(json.dumps(dict(row, **change)) + '\n')
    with pytest.raises(ValueError):
        recorded_cases(path)


def test_order_audit_requires_all_six_successful_permutations():
    from bin.evaluate_local_decisions import choice_orders, order_stability
    criteria = dict.fromkeys(('change_strategy', 'wait', 'report_blocker'))
    orders = choice_orders(criteria, True)
    assert len(orders) == len(set(orders)) == 6
    assert choice_orders(criteria) == [tuple(criteria)]
    rows = [{'case': 'live', 'choice_order': order,
             'response': {'answers': {'next_action': {'choice': 'wait'}}}} for order in orders]
    assert order_stability(rows)['live']['stable'] is True
    assert order_stability(rows[:1])['live']['stable'] is None
    assert order_stability([rows[0]] * 6)['live']['complete'] is False
    rows[-1]['response']['answers']['next_action']['choice'] = 'change_strategy'
    assert order_stability(rows)['live']['stable'] is False
    rows[-1].pop('response')
    rows[-1]['error_type'] = 'TimeoutError'
    assert order_stability(rows)['live']['stable'] is None


def test_preserve_server_action_without_execution_authority():
    from bin.evaluate_local_decisions import server_action_signal
    assert server_action_signal(b'{"answers":{"next_action":{"action":{"act_probability":0.12}}}}') == {
        'act_probability': 0.12, 'execution_authority': False,
    }
    assert server_action_signal(b'{"answers":{"next_action":{"choice":"wait"}}}') is None
    for value in (True, -0.1, 1.1, '0.5', None, float('nan'), float('inf')):
        with pytest.raises(ValueError, match='act_probability'):
            server_action_signal(json.dumps({'answers': {'next_action': {'action': {'act_probability': value}}}}))
