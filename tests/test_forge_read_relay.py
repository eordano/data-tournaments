import json
import threading
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
import pytest
from bin import forge_read_relay as relay


@pytest.mark.parametrize('path', ['/api/v1/repos/other/repo', '/api/v1/repos/decentraland/../agents/private', '/api/v1/repos/decentraland/repo/hooks', '/api/v1/repos/decentraland/repo/actions/secrets', '/api/v1/repos/decentraland/repo%2f..', '/api/v1/repos/decentraland/repo/issues?token=secret', 'https://evil/api/v1/repos/agents/private', '/api/v1/repos/decentraland/repo/issues?limit=1000'])
def test_unknown_orgs_operations_and_path_tricks_are_denied(path):
    with pytest.raises(relay.Denied): relay.parse_path(path)


def fake_reader(monkeypatch, upstream, mirror=None):
    reader=relay.Relay('secret'); calls=[]
    def get(url, *, authenticated=False):
        calls.append((url, authenticated))
        if url.startswith(relay.GITHUB):
            if isinstance(upstream, Exception): raise upstream
            return upstream
        if url == relay.forge_origin()+'/api/v1/repos/decentraland/example':
            return mirror or {'full_name':'decentraland/example','mirror':True,'original_url':'https://github.com/decentraland/example.git'}
        return {'evidence':'read'}
    monkeypatch.setattr(reader,'get',get)
    return reader,calls


def test_public_upstream_is_rechecked_without_credentials(monkeypatch):
    upstream={'full_name':'decentraland/example','private':False,'visibility':'public'}
    reader,calls=fake_reader(monkeypatch,upstream)
    assert reader.read('/api/v1/repos/decentraland/example/issues/1') == {'evidence':'read'}
    assert calls[0] == ('https://api.github.com/repos/decentraland/example',False)
    assert all(auth for url,auth in calls if url.startswith(relay.forge_origin()))
    upstream.update(private=True,visibility='private'); calls.clear()
    with pytest.raises(relay.Denied): reader.read('/api/v1/repos/decentraland/example/issues/1')
    assert len(calls)==1  # No stale allow and no private Forge content read.


@pytest.mark.parametrize('upstream', [[], None, {}, {'full_name':'other/example','private':False,'visibility':'public'}, {'full_name':'decentraland/example','private':True,'visibility':'private'}, urllib.error.HTTPError('https://api.github.com',403,'rate limited',{},None)])
def test_unverified_upstream_never_reaches_forge(monkeypatch,upstream):
    reader,calls=fake_reader(monkeypatch,upstream)
    with pytest.raises((relay.Denied,urllib.error.HTTPError)):reader.read('/api/v1/repos/decentraland/example/issues')
    assert len(calls)==1


def test_mirror_must_point_at_same_verified_public_upstream(monkeypatch):
    reader,calls=fake_reader(monkeypatch,{'full_name':'decentraland/example','private':False,'visibility':'public'}, {'full_name':'decentraland/example','mirror':True,'original_url':'https://github.com/private/secret.git'})
    with pytest.raises(relay.Denied):reader.read('/api/v1/repos/decentraland/example/issues/1')
    assert len(calls)==2


def test_private_auto_mine_is_allowed_without_github_lookup(monkeypatch):
    reader,calls=fake_reader(monkeypatch,None)
    assert reader.read('/api/v1/repos/agents/private/contents/src?ref=dev') == {'evidence':'read'}
    assert calls == [('https://forge.example.com/api/v1/repos/agents/private/contents/src?ref=dev',True)]


def test_http_writes_rejected_and_request_credentials_not_forwarded(monkeypatch):
    reader,calls=fake_reader(monkeypatch,None)
    server=ThreadingHTTPServer(('127.0.0.1',0),relay.handler_for(reader))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    url=f'http://127.0.0.1:{server.server_port}/api/v1/repos/agents/private/issues'
    try:
        for method in ['POST','PATCH','PUT','DELETE','HEAD']:
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(urllib.request.Request(url,method=method),timeout=2)
            assert exc.value.code==405
        assert calls==[]
        with urllib.request.urlopen(urllib.request.Request(url,headers={'Authorization':'Bearer attacker'}),timeout=2) as r:
            assert json.load(r)=={'evidence':'read'}
        assert len(calls)==1
    finally:server.shutdown();server.server_close();thread.join()


def test_credentials_and_redirects_cannot_escape_forge():
    with pytest.raises(relay.Denied):relay.Relay('secret').get('https://evil.invalid/',authenticated=True)
    with pytest.raises(relay.Denied):relay.NoRedirect().redirect_request(None,None,302,'',{},'https://evil.invalid/')


@pytest.mark.parametrize('status,content_type,body,allowed', [
    (200, 'application/x-git-upload-pack-advertisement', b'001e# service=git-upload-pack\n0000', True),
    (200, 'text/html', b'001e# service=git-upload-pack\n0000', False),
    (200, 'application/x-git-upload-pack-advertisement', b'login required', False),
    (304, 'application/x-git-upload-pack-advertisement', b'001e# service=git-upload-pack\n0000', False),
])
def test_quota_fallback_requires_fresh_anonymous_git_advertisement(monkeypatch,status,content_type,body,allowed):
    import io
    error=urllib.error.HTTPError(relay.GITHUB,403,'quota',{'X-RateLimit-Remaining':'0'},None)
    reader,calls=fake_reader(monkeypatch,error)
    requests=[]
    class Response(io.BytesIO):
        pass
    def open_request(request,timeout):
        requests.append(request)
        response=Response(body);response.status=status;response.headers={'Content-Type':content_type}
        return response
    monkeypatch.setattr(reader.opener,'open',open_request)
    if allowed:
        assert reader.read('/api/v1/repos/decentraland/example/issues')=={'evidence':'read'}
    else:
        with pytest.raises(relay.Denied):reader.read('/api/v1/repos/decentraland/example/issues')
        assert len(calls)==1
    assert requests[0].full_url=='https://github.com/decentraland/example.git/info/refs?service=git-upload-pack'
    assert not requests[0].has_header('Authorization')
    assert not requests[0].has_header('Cookie')


def test_private_git_denial_after_quota_never_reaches_forge(monkeypatch):
    error=urllib.error.HTTPError(relay.GITHUB,403,'quota',{'X-RateLimit-Remaining':'0'},None)
    reader,calls=fake_reader(monkeypatch,error)
    def denied(*args,**kwargs):raise urllib.error.HTTPError('https://github.com',401,'private',{},None)
    monkeypatch.setattr(reader.opener,'open',denied)
    with pytest.raises(urllib.error.HTTPError):reader.read('/api/v1/repos/decentraland/example/issues')
    assert len(calls)==1


@pytest.mark.parametrize('upstream_status,expected', [(404,404),(403,503),(429,503),(500,503)])
def test_http_missing_resource_is_not_a_retryable_outage(monkeypatch,upstream_status,expected):
    reader=relay.Relay('secret')
    def fail(path):raise urllib.error.HTTPError('https://forge.example.com/private-detail',upstream_status,'sensitive upstream detail',{},None)
    monkeypatch.setattr(reader,'read',fail)
    server=ThreadingHTTPServer(('127.0.0.1',0),relay.handler_for(reader))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/api/v1/repos/decentraland/example/contents/missing',timeout=2)
        assert exc.value.code==expected
        body=exc.value.read()
        assert b'sensitive' not in body and b'private-detail' not in body
        if expected==404:assert json.loads(body)['error']=='Repository or resource not found'
    finally:server.shutdown();server.server_close();thread.join()


@pytest.mark.parametrize('suffix', ['contents/', 'contents//src', 'contents/../secret', 'contents/./src'])
def test_malformed_path_is_not_reported_as_an_org_denial(suffix):
    with pytest.raises(relay.Denied, match='Invalid repository path'):
        relay.parse_path('/api/v1/repos/agents/example/' + suffix)
