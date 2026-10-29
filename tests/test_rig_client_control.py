import base64
import json
import re
import pytest
from bin.rig_client_control import script_for
from bin.rig_client_policy import ClientRequest


@pytest.mark.parametrize('platform', ['windows', 'macos'])
def test_input_is_data_not_remote_shell_source(platform):
    hostile = "'; $(whoami); `id`; /Users/user/.ssh/id_ed25519"
    request = ClientRequest.parse({'host': 'windows-1', 'action': 'mcp', 'method': 'send_chat', 'arguments': {'message': hostile}})
    script = script_for({'platform': platform, 'lock': '/Users/user/rig/state/lane.lock'}, 'a' * 32, request)
    assert hostile not in script
    pattern = r"(?:FromBase64String|strict_decode64)\('([A-Za-z0-9+/=]+)'\)"
    payload = json.loads(base64.b64decode(re.search(pattern, script)[1]))
    assert payload['rpc']['params']['arguments']['message'] == hostile
    assert payload['session_id'] == 'a' * 32
    assert '8123' in script


@pytest.mark.parametrize('session', ['../another', 'a'*31, 'a'*32+';whoami', None])
def test_remote_state_path_cannot_be_chosen_by_agent(session):
    request = ClientRequest.parse({'host': 'macos-1', 'action': 'mcp', 'method': 'get_player_state'})
    with pytest.raises(ValueError, match='session'):
        script_for({'platform': 'macos', 'lock': '/Users/user/rig/state/lane.lock'}, session, request)


def test_tool_discovery_preserves_mcp_protocol():
    request = ClientRequest.parse({'host': 'macos-1', 'action': 'mcp', 'method': 'tools/list'})
    script = script_for({'platform': 'macos', 'lock': '/Users/user/rig/state/lane.lock'}, 'b'*32, request)
    encoded = re.search(r"strict_decode64\('([A-Za-z0-9+/=]+)'\)", script)[1]
    assert json.loads(base64.b64decode(encoded))['rpc'] == {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}


from tests.test_rig_client_queue import authorized
from tests.test_rig_capabilities import active_lane
from tests.test_lane_execution import correction
from tests.test_campaign_automation import automation_home
from bin import dbutil, rig_client_queue, rig_client_control


def test_mcp_requires_a_running_client_owned_by_the_caller(authorized, monkeypatch):
    token, job = authorized
    session = rig_client_queue.request(token, {'host': 'windows-1', 'action': 'start'})
    config = {'workers': [{'id': 'windows-1', 'platform': 'windows', 'transport': 'windows-1'}]}
    value = {'host': 'windows-1', 'action': 'mcp', 'method': 'get_player_state'}
    with pytest.raises(ValueError, match='No running client'):
        rig_client_control.call(token, value, config=config, rig='/rig')
    with dbutil.connect() as conn:
        conn.execute("UPDATE campaign_rig_client SET state='running' WHERE session_id=?", (session['session_id'],))
    seen = []
    def remote(worker, rig, script):
        seen.append(worker['id'])
        return '{"jsonrpc":"2.0","id":1,"result":{"content":[]}}'
    monkeypatch.setattr(rig_client_control.unity_executor, 'remote', remote)
    assert rig_client_control.call(token, value, config=config, rig='/rig')['result'] == {'content': []}
    assert seen == ['windows-1']
    with pytest.raises(ValueError, match='No running client'):
        rig_client_control.call(token, dict(value, host='macos-1'), config=config, rig='/rig')
    assert seen == ['windows-1']
