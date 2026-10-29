import pytest
from bin.rig_client_policy import ClientRequest, verify_owned_process


@pytest.mark.parametrize('field,value', [
    ('command', 'powershell -Command whoami'), ('path', 'C:/Users/user/.ssh'),
    ('url', 'https://github.com'), ('realm', 'https://evil.invalid'),
    ('args', ['--base-domain', 'evil.invalid']), ('env', {'HTTP_PROXY': 'http://evil.invalid'}),
    ('binary', '/bin/sh'), ('script', 'rm -rf ~'), ('session_id', 'another-work-order'),
])
def test_agent_cannot_escape_named_actions(field, value):
    with pytest.raises(ValueError, match='Extra Rig fields'):
        ClientRequest.parse({'host': 'windows-1', 'action': 'start', field: value})


@pytest.mark.parametrize('host', ['other-host', 'windows-1;whoami', '../macos-1', {}, None])
def test_only_native_pool_hosts_are_addressable(host):
    with pytest.raises(ValueError, match='host'):
        ClientRequest.parse({'host': host, 'action': 'status'})


@pytest.mark.parametrize('position', [[True, 0], [1.5, 0], [float('nan'), 0], [151, 0], ['0;whoami', 0], '0,0'])
def test_coordinates_cannot_inject_client_arguments(position):
    with pytest.raises(ValueError, match='Position'):
        ClientRequest.parse({'host': 'macos-1', 'action': 'start', 'position': position})


@pytest.mark.parametrize('duration', [True, -1, 0, 901, '300'])
def test_agent_cannot_request_unbounded_client_runtime(duration):
    with pytest.raises(ValueError, match='duration'):
        ClientRequest.parse({'host': 'windows-1', 'action': 'start', 'duration_seconds': duration})


def test_client_uses_dcl_one_without_arbitrary_launch_arguments():
    request = ClientRequest.parse({'host': 'macos-1', 'action': 'start', 'position': [-10, 25]})
    assert request.launch_arguments() == ['--realm', 'https://dcl.one', '--base-domain', 'dcl.one', '--position', '-10,25', '--mcp-port', '8123', '--skip-auth-screen', 'true', '--skip-version-check', '--skip-minimum-specs-screen']


@pytest.mark.parametrize('action', ['status', 'logs', 'stop'])
def test_non_start_actions_do_not_accept_launch_parameters(action):
    with pytest.raises(ValueError, match='Extra Rig fields'):
        ClientRequest.parse({'host': 'windows-1', 'action': action, 'position': [0, 0]})


@pytest.mark.parametrize('changed', ['session_id', 'executable', 'process_id', 'started_at'])
def test_pid_reuse_and_other_sessions_cannot_be_stopped(changed):
    identity = {'session_id': 'a'*32, 'executable': 'fixed/client', 'process_id': 123, 'started_at': '2026-09-18T00:00:00Z'}
    assert verify_owned_process(identity, **identity)
    receipt = dict(identity, **{changed: 'different'})
    with pytest.raises(ValueError, match='ownership changed'):
        verify_owned_process(receipt, **identity)


@pytest.mark.parametrize('method', ['click_entity', 'walk', 'move_to', 'teleport', 'screenshot', 'tools/list'])
def test_mcp_experience_controls_are_allowed(method):
    request = ClientRequest.parse({'host': 'windows-1', 'action': 'mcp', 'method': method, 'arguments': {}})
    assert request.interaction_json is not None


@pytest.mark.parametrize('method', ['find_objects', 'click', 'tap', 'set_text', 'press_key', 'scroll', 'screenshot'])
def test_alttester_ui_controls_are_allowed(method):
    assert ClientRequest.parse({'host': 'macos-1', 'action': 'alttester', 'method': method}).interaction_json


@pytest.mark.parametrize('action,method', [('mcp', 'execute_shell'), ('alttester', 'call_static_method'), ('alttester', 'get_server_logging'), ('mcp', 'http_proxy')])
def test_client_protocols_do_not_reintroduce_host_execution(action, method):
    with pytest.raises(ValueError, match='Only client interaction'):
        ClientRequest.parse({'host': 'windows-1', 'action': action, 'method': method})
