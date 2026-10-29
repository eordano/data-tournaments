import io
import json
import urllib.error
from unittest.mock import Mock
import pytest
from bin import campaign_rig as rig


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv('RIG_CLIENT_URL', rig.ENDPOINT)
    monkeypatch.setenv('RIG_CLIENT_TOKEN', 'test-session-secret')
    opener = Mock()
    opener.open.return_value = io.BytesIO(b'{"state":"available"}')
    build = Mock(return_value=opener)
    monkeypatch.setattr(rig.urllib.request, 'build_opener', build)
    return opener, build


def test_fixed_authenticated_endpoint_without_proxies(transport):
    opener, build = transport
    value = {'host':'windows-1','action':'mcp','method':'tools/list'}
    assert rig.request(value) == {'state':'available'}
    req = opener.open.call_args.args[0]
    assert req.full_url == rig.ENDPOINT and req.method == 'POST'
    assert req.get_header('Authorization') == 'Bearer test-session-secret'
    assert json.loads(req.data) == value
    assert build.call_args.args[0].proxies == {}
    assert isinstance(build.call_args.args[1], rig.NoRedirect)


@pytest.mark.parametrize('value', [
    {'host':'other-host','action':'status'},
    {'host':'windows-1','action':'shell'},
    {'host':'windows-1','action':'start','url':'https://example.org'},
    {'host':'windows-1','action':'start','duration_seconds':901},
    {'host':'windows-1','action':'mcp','method':'execute_shell'},
    {'host':'macos-1','action':'alttester','method':'CallComponentMethod'},
])
def test_forbidden_requests_never_reach_network(transport,value):
    with pytest.raises(ValueError): rig.request(value)
    transport[1].assert_not_called()


def test_endpoint_cannot_be_redirected_by_environment(transport,monkeypatch):
    monkeypatch.setenv('RIG_CLIENT_URL','https://example.org')
    with pytest.raises(ValueError): rig.request({'host':'windows-1','action':'status'})
    transport[1].assert_not_called()


def test_missing_credential_fails_closed(transport,monkeypatch):
    monkeypatch.delenv('RIG_CLIENT_TOKEN')
    with pytest.raises(ValueError): rig.request({'host':'windows-1','action':'status'})
    transport[1].assert_not_called()


def test_redirects_refused():
    with pytest.raises(ValueError): rig.NoRedirect().redirect_request(None,None,302,'',{},'https://example.org')


def test_response_cannot_echo_token(transport):
    transport[0].open.return_value=io.BytesIO(b'{"echo":"test-session-secret"}')
    assert rig.request({'host':'windows-1','action':'status'}) == {'echo':'[redacted]'}


def test_response_size_bound(transport,monkeypatch):
    monkeypatch.setattr(rig,'MAX_RESPONSE_BYTES',4)
    with pytest.raises(ValueError,match='exceeds'):rig.request({'host':'windows-1','action':'status'})


def test_http_error_does_not_echo_credentials(transport,monkeypatch,capsys):
    transport[0].open.side_effect=urllib.error.HTTPError(rig.ENDPOINT,403,'test-session-secret',{},None)
    monkeypatch.setattr('sys.argv',['campaign_rig.py','{"host":"windows-1","action":"status"}'])
    assert rig.main()==1
    captured=capsys.readouterr()
    assert 'test-session-secret' not in captured.out+captured.err
