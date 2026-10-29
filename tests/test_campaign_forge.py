import io
import json
import pytest
from bin import campaign_forge, campaign_vm_agent, forge_read_relay


def test_scoped_read_helper_never_sends_credentials(monkeypatch):
    calls = []
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            return io.BytesIO(json.dumps({'private': True}).encode())
    monkeypatch.setattr(campaign_forge.urllib.request, 'build_opener', lambda *a: Opener())
    assert campaign_forge.fetch('agents/example', 'contents/src?ref=dev') == {'private': True}
    assert calls[0].full_url == campaign_forge.RELAY + '/api/v1/repos/agents/example/contents/src?ref=dev'
    assert calls[0].method == 'GET'
    assert not calls[0].has_header('Authorization')
    # Owners are the relay's boundary; the guest checks only the shape.
    with pytest.raises(ValueError): forge_read_relay.parse_path('/api/v1/repos/other/repo')
    for repo, resource in [('agents/../other', ''), ('agents/repo', 'hooks'), ('agents/repo', 'contents/../../secret')]:
        with pytest.raises(ValueError): campaign_forge.fetch(repo, resource)
    assert len(calls) == 1


@pytest.mark.parametrize('kind', ['investigation', 'bug-fix'])
def test_prompt_explains_repository_read_scope(kind):
    prompt = campaign_vm_agent._prompt({'work_order': {'work_type': kind}})
    assert 'campaign_forge.py OWNER/REPO RESOURCE' in prompt
    assert 'including private' in prompt
    assert 'verified public GitHub decentraland mirrors' in prompt


def test_source_text_preserves_utf8_and_newlines():
    import base64
    expected = 'const message = "café";\n'
    encoded = base64.b64encode(expected.encode()).decode()
    assert campaign_forge.source_text({'encoding': 'base64', 'content': encoded[:8]+'\r\n'+encoded[8:]}) == expected


@pytest.mark.parametrize('value', [[], {}, {'encoding':'utf-8','content':'hello'}, {'encoding':'base64','content':{}}, {'encoding':'base64','content':'!!!!'}, {'encoding':'base64','content':'/w=='}, {'encoding':'base64','content':'AA=='}])
def test_source_text_rejects_non_source_responses(value):
    with pytest.raises(ValueError):
        campaign_forge.source_text(value)


def test_text_cli_uses_existing_scoped_fetch(monkeypatch, capsys):
    calls = []
    def fetch(repo, resource):
        calls.append((repo, resource))
        return {'encoding':'base64', 'content':'eFxu'}
    monkeypatch.setattr(campaign_forge, 'fetch', fetch)
    monkeypatch.setattr(campaign_forge.sys, 'argv', ['campaign_forge.py','agents/example','contents/a.cs?ref=abc','--text'])
    assert campaign_forge.main() == 0
    assert capsys.readouterr().out == 'x\\n'
    assert calls == [('agents/example','contents/a.cs?ref=abc')]


@pytest.mark.parametrize('resource,canonical', [('contents/', 'contents'), ('contents/?ref=dev', 'contents?ref=dev')])
def test_root_contents_alias_uses_canonical_read(monkeypatch, resource, canonical):
    calls = []
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            return io.BytesIO(b'[]')
    monkeypatch.setattr(campaign_forge.urllib.request, 'build_opener', lambda *a: Opener())
    assert campaign_forge.fetch('decentraland/example', resource) == []
    assert calls[0].full_url.endswith('/decentraland/example/' + canonical)
    assert not calls[0].has_header('Authorization')
    for bad in ('contents//', 'contents/../', 'contents/?token=secret'):
        with pytest.raises(ValueError):
            campaign_forge.fetch('decentraland/example', bad)
    assert len(calls) == 1
