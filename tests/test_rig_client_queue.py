import pytest
from bin import rig_capabilities, rig_client_queue, dbutil
from tests.test_rig_capabilities import active_lane
from tests.test_lane_execution import correction
from tests.test_campaign_automation import automation_home


@pytest.fixture
def authorized(active_lane):
    lane, job = active_lane
    rig_client_queue.init()
    token = rig_capabilities.issue(lane['id'], lane['work_order']['id'])
    return token, job


def test_start_is_idempotent_and_stop_cancels_only_own_pending_client(authorized):
    token, _ = authorized
    value = {'host': 'windows-1', 'action': 'start'}
    first = rig_client_queue.request(token, value)
    assert first['state'] == 'queued'
    assert rig_client_queue.request(token, value)['session_id'] == first['session_id']
    assert rig_client_queue.request(token, {'host': 'windows-1', 'action': 'stop'})['state'] == 'cancelled'
    assert rig_client_queue.request(token, value)['session_id'] != first['session_id']


def test_other_work_order_cannot_read_stop_or_replace_a_client(authorized, monkeypatch):
    token, job = authorized
    first = rig_client_queue.request(token, {'host': 'macos-1', 'action': 'start'})
    # Authentication is independently covered by capability tests. Supply another
    # resolved principal to exercise queue ownership for every action.
    monkeypatch.setattr(rig_capabilities, 'resolve', lambda _: {'execution_id': job['id'] + 1})
    for action in ('status', 'logs', 'stop'):
        assert rig_client_queue.request('other', {'host': 'macos-1', 'action': action}) == {'state': 'idle'}
    with pytest.raises(ValueError, match='another work order'):
        rig_client_queue.request('other', {'host': 'macos-1', 'action': 'start'})
    with dbutil.connect(readonly=True) as conn:
        assert conn.execute('SELECT state FROM campaign_rig_client WHERE session_id=?', (first['session_id'],)).fetchone()[0] == 'queued'


def test_running_stop_is_a_supervisor_intent_not_a_pid_kill(authorized):
    token, _ = authorized
    job = rig_client_queue.request(token, {'host': 'windows-1', 'action': 'start'})
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_rig_client SET state='running' WHERE session_id=?", (job['session_id'],))
    assert rig_client_queue.request(token, {'host': 'windows-1', 'action': 'stop'})['state'] == 'stopping'
