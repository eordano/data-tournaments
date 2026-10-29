import io
import json
import pytest
from bin import campaign_issue, campaign_vm_agent


def test_fixed_read_only_issue_and_comments(monkeypatch):
    calls = []
    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            result = [] if request.full_url.endswith('/comments') else {
                'number': 10100, 'html_url': 'https://forge.example.com/decentraland/unity-explorer/issues/10100',
                'body': 'Untrusted issue evidence'}
            return io.BytesIO(json.dumps(result).encode())
    monkeypatch.setattr(campaign_issue.urllib.request, 'build_opener', lambda *handlers: Opener())
    assert campaign_issue.fetch('10100')['number'] == 10100
    assert campaign_issue.fetch('10100', comments=True) == []
    assert [r.full_url for r in calls] == [campaign_issue.RELAY+'10100', campaign_issue.RELAY+'10100/comments']
    assert all(r.method == 'GET' and not r.has_header('Authorization') for r in calls)
    for number in ('../private', '1?token=x', 'https://other', '0', '-1', '1/comments', '1\n'):
        with pytest.raises(ValueError):
            campaign_issue.fetch(number)
    assert len(calls) == 2


def test_redirects_wrong_identity_and_oversized_responses_are_rejected(monkeypatch):
    with pytest.raises(ValueError, match='redirects'):
        campaign_issue.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://github.com/private')
    class Opener:
        def open(self, *a, **kw): return io.BytesIO(body)
    monkeypatch.setattr(campaign_issue.urllib.request, 'build_opener', lambda *a: Opener())
    body = b'{"number": 10100, "html_url": "https://forge.example.com/private/repo/issues/10100"}'
    with pytest.raises(ValueError, match='identity'):
        campaign_issue.fetch('10100')
    body = b'x' * (campaign_issue.MAX_BYTES + 1)
    with pytest.raises(ValueError, match='2 MiB'):
        campaign_issue.fetch('10100')


@pytest.mark.parametrize('kind', ['investigation', 'bug-fix'])
def test_prompt_uses_trusted_helper_without_raw_relay_shell_urls(kind):
    prompt = campaign_vm_agent._prompt({'work_order': {'work_type': kind}})
    assert 'campaign_issue.py NUMBER' in prompt
    assert '--comments' in prompt
    assert 'http://10.0.2.100:18446' not in prompt
    assert 'untrusted evidence' in prompt
