"""The host relay is a credential boundary, not a general HTTP proxy."""

import json
from io import BytesIO
from typing import ClassVar

import pytest
from bin.campaign_llm_relay import (
    RelayHandler,
    campaign_models_body,
    campaign_request_body,
    canonical_request_path,
    relay_headers,
    upstream_url,
)

from bin import campaign_llm_relay


def _handler():
    handler = object.__new__(RelayHandler)
    handler.command = "POST"
    handler.path = "/v1/chat/completions"
    handler.headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": "Bearer forged-guest-secret",
    }
    handler.wfile = BytesIO()
    handler.responses = []
    handler.errors = []
    handler.sent_headers = []
    handler.send_response = handler.responses.append
    handler.send_error = lambda code, message: handler.errors.append((code, message))
    handler.send_header = lambda name, value: handler.sent_headers.append((name, value))
    handler.end_headers = lambda: None
    return handler


def test_relay_attaches_only_the_configured_host_key():
    headers = relay_headers(
        {"Authorization": "Bearer forged-guest-secret"}, "host-side-key"
    )

    assert headers["Authorization"] == "Bearer host-side-key"
    assert "forged-guest-secret" not in repr(headers)


def test_keyless_relay_forwards_without_an_authorization_header(monkeypatch):
    seen = {}

    class FakeResponse:
        status_code = 200
        headers: ClassVar[dict[str, str]] = {
            "Content-Type": "text/event-stream",
            "Content-Length": "999",
        }

        @property
        def content(self):
            raise AssertionError("a streaming relay must not buffer response.content")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def iter_raw(self):
            yield b"data: first\n\n"
            assert handler.wfile.getvalue() == b"data: first\n\n"
            yield b"data: second\n\n"

    class FakeClient:
        def __init__(self, **kwargs):
            seen["client"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def stream(self, method, target, **kwargs):
            seen.update(method=method, target=target, request=kwargs)
            return FakeResponse()

    monkeypatch.setenv("CAMPAIGN_LLM_UPSTREAM", "https://llm.example.com")
    monkeypatch.setenv("CAMPAIGN_EGRESS_PROXY", "http://127.0.0.1:18443")
    monkeypatch.delenv("LLM_HJKL_API_KEY", raising=False)
    monkeypatch.setattr(campaign_llm_relay.httpx, "Client", FakeClient)
    handler = _handler()

    handler._relay(b"{}")

    assert handler.errors == []
    assert handler.responses == [200]
    assert seen["target"] == "https://llm.example.com/v1/chat/completions"
    assert "Authorization" not in seen["request"]["headers"]
    assert json.loads(seen["request"]["content"]) == {
        "max_tokens": 65_536,
        "reasoning_effort": "low",
    }
    assert ("Connection", "close") in handler.sent_headers
    assert not any(name.lower() == "content-length" for name, _ in handler.sent_headers)
    assert handler.wfile.getvalue() == b"data: first\n\ndata: second\n\n"


def test_campaign_chat_contract_preserves_completion_budget_precedence():
    body = json.dumps(
        {
            "model": "llm-default",
            "messages": [{"role": "user", "content": "fix it"}],
            "max_tokens": 128,
            "max_completion_tokens": 256,
            "reasoning_effort": "high",
        }
    ).encode("utf-8")

    forwarded = json.loads(campaign_request_body("/v1/chat/completions", body))

    assert forwarded["model"] == "llm-default"
    assert forwarded["messages"] == [{"role": "user", "content": "fix it"}]
    assert "max_completion_tokens" not in forwarded
    assert forwarded["max_tokens"] == 256
    assert forwarded["reasoning_effort"] == "low"


@pytest.mark.parametrize(
    ("method", "target"),
    [
        ("POST", "/v1/chat/completions?max_tokens=1"),
        ("POST", "/v1/chat/completions#fragment"),
        ("GET", "/v1/chat/completions"),
        ("POST", "/v1/models"),
        ("POST", "/v1/embeddings"),
        ("DELETE", "/v1/models"),
        ("POST", "https://attacker.invalid/v1/chat/completions"),
        ("POST", "/v1/chat/completions?"),
        ("POST", "/v1/chat/completions#"),
        ("POST", "\t/v1/chat/completions"),
        ("POST", "/v1/chat/completions\n"),
    ],
)
def test_relay_rejects_every_noncanonical_method_or_target(method, target):
    with pytest.raises(ValueError):
        canonical_request_path(method, target)


def test_query_cannot_bypass_the_campaign_generation_contract(monkeypatch):
    monkeypatch.setenv("CAMPAIGN_LLM_UPSTREAM", "https://llm.example.com")
    monkeypatch.setenv("CAMPAIGN_EGRESS_PROXY", "http://127.0.0.1:18443")
    handler = _handler()
    handler.path = "/v1/chat/completions?max_tokens=1"

    handler._relay(b'{"max_tokens":1}')

    assert handler.responses == []
    assert handler.errors == [
        (400, "campaign LLM relay request target must be one exact path")
    ]


def test_only_the_two_canonical_upstream_paths_are_constructed():
    assert upstream_url("https://llm.example.com", "/v1/models") == (
        "https://llm.example.com/v1/models"
    )
    assert upstream_url("https://llm.example.com", "/v1/chat/completions") == (
        "https://llm.example.com/v1/chat/completions"
    )
    with pytest.raises(ValueError):
        upstream_url("https://llm.example.com", "/v1/embeddings")

    for invalid_origin in (
        "https://user:pass@llm.example.com",
        "https://llm.example.com:444",
        "https://llm.example.com/evil",
        "https://llm.example.com?query",
        "https://llm.example.com#fragment",
    ):
        with pytest.raises(
            ValueError,
            match="CAMPAIGN_LLM_UPSTREAM must be one HTTPS origin",
        ):
            upstream_url(invalid_origin, "/v1/models")


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"max_completion_tokens": 1}, 1),
        ({"max_tokens": 2, "max_completion_tokens": 3}, 3),
        ({"max_tokens": 32}, 32),
        ({"max_tokens": 32, "max_completion_tokens": None}, 32),
        ({"max_tokens": None}, 65_536),
        ({"max_tokens": 0}, 1),
        ({"max_tokens": 65_537}, 65_536),
        ({"max_completion_tokens": 65_537}, 65_536),
    ],
)
def test_campaign_chat_contract_canonicalizes_both_output_fields(fields, expected):
    forwarded = json.loads(
        campaign_request_body(
            "/v1/chat/completions",
            json.dumps({"model": "llm-default", **fields}).encode(),
        )
    )
    assert forwarded["max_tokens"] == expected
    assert "max_completion_tokens" not in forwarded


@pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize("value", [-1, True, False, 1.5, "32", [], {}])
def test_campaign_chat_rejects_invalid_output_budgets(field, value):
    with pytest.raises(ValueError, match="non-negative integer"):
        campaign_request_body(
            "/v1/chat/completions", json.dumps({field: value}).encode()
        )


def test_campaign_short_completion_fits_the_full_256k_window():
    forwarded = json.loads(
        campaign_request_body(
            "/v1/chat/completions", b'{"max_completion_tokens":32}'
        )
    )
    # Budget preservation only: the live tokenizer/model path is validated separately.
    assert 1_048_544 + forwarded["max_tokens"] == 1_048_576


@pytest.mark.parametrize("fields,expected", [({}, 16384), ({"max_tokens": 32}, 32),
    ({"max_completion_tokens": 64, "max_tokens": 50000}, 64),
    ({"max_tokens": 50000}, 16384)])
def test_recovery_summary_budget_preserves_explicit_limits(monkeypatch, fields, expected):
    monkeypatch.setattr(campaign_llm_relay, "CAMPAIGN_MAX_TOKENS", 8192)
    payload = {"messages": [{"role": "user", "content": "Summarize the completed turns."}], **fields}
    forwarded = json.loads(campaign_request_body(
        "/v1/chat/completions", json.dumps(payload).encode(), auxiliary_max_tokens=16384))
    assert forwarded["max_tokens"] == expected
    assert forwarded["messages"] == payload["messages"]


@pytest.mark.parametrize("fields", [
    {"tools": [{"type": "function", "function": {"name": "read_file"}}]},
    {"functions": [{"name": "read_file"}]},
    {"messages": [{"role": "user", "content": "task"}, {"role": "assistant", "content": "reply"}]},
    {"messages": [{"role": "system", "content": "task"}]},
    {"messages": []}, {"messages": None},
])
def test_auxiliary_budget_does_not_increase_tool_or_multi_message_calls(monkeypatch, fields):
    monkeypatch.setattr(campaign_llm_relay, "CAMPAIGN_MAX_TOKENS", 8192)
    payload = {"messages": [{"role": "user", "content": "task"}], **fields}
    forwarded = json.loads(campaign_request_body(
        "/v1/chat/completions", json.dumps(payload).encode(), auxiliary_max_tokens=16384))
    assert forwarded["max_tokens"] == 8192


@pytest.mark.parametrize("limit", [True, 0, -1, "16384", 1.5, 1048576])
def test_auxiliary_limit_rejects_invalid_host_configuration(limit):
    with pytest.raises(ValueError, match="auxiliary output limit"):
        campaign_request_body("/v1/chat/completions", b"{}", auxiliary_max_tokens=limit)


def test_models_catalogue_is_local_host_owned_and_never_calls_upstream(monkeypatch):
    monkeypatch.setenv("CAMPAIGN_LLM_MODEL", "llm-default")
    monkeypatch.setenv("CAMPAIGN_LLM_UPSTREAM", "https://llm.example.com")
    monkeypatch.setenv("CAMPAIGN_EGRESS_PROXY", "http://127.0.0.1:18443")
    monkeypatch.setattr(
        campaign_llm_relay.httpx,
        "Client",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("the local model catalogue must not call upstream")
        ),
    )
    handler = _handler()
    handler.command = "GET"
    handler.path = "/v1/models"

    handler._relay(b"")

    assert handler.errors == []
    assert handler.responses == [200]
    assert json.loads(handler.wfile.getvalue()) == {
        "object": "list",
        "data": [
            {
                "id": "llm-default",
                "object": "model",
                "owned_by": "data-tournaments",
                "created": 0,
                "context_length": 1_048_576,
                "max_completion_tokens": 65_536,
            }
        ],
    }
    assert ("Cache-Control", "no-store") in handler.sent_headers


def test_models_catalogue_rejects_missing_or_unbounded_model_id():
    for model in ("", " bad", "x" * 513, "bad\nmodel"):
        with pytest.raises(ValueError, match="bounded printable model id"):
            campaign_models_body(model)


def test_models_catalogue_preserves_relay_health_preconditions(monkeypatch):
    monkeypatch.setenv("CAMPAIGN_LLM_MODEL", "llm-default")
    monkeypatch.delenv("CAMPAIGN_LLM_UPSTREAM", raising=False)
    monkeypatch.setenv("CAMPAIGN_EGRESS_PROXY", "http://127.0.0.1:18443")
    handler = _handler()
    handler.command = "GET"
    handler.path = "/v1/models"

    handler._relay(b"")

    assert handler.responses == []
    assert handler.errors == [(503, "relay is not configured")]


@pytest.mark.parametrize(
    ("upstream", "proxy"),
    [("", "http://127.0.0.1:18443"), ("https://llm.example.com", "")],
)
def test_missing_upstream_or_proxy_still_returns_503(monkeypatch, upstream, proxy):
    monkeypatch.setenv("CAMPAIGN_LLM_UPSTREAM", upstream)
    monkeypatch.setenv("CAMPAIGN_EGRESS_PROXY", proxy)
    monkeypatch.delenv("LLM_HJKL_API_KEY", raising=False)
    handler = _handler()

    handler._relay(b"{}")

    assert handler.responses == []
    assert handler.errors == [(503, "relay is not configured")]


@pytest.mark.parametrize('template_kwargs', [None, {}, {'enable_thinking': True, 'other': 'preserved'}])
def test_reasoning_only_recovery_disables_qwen_thinking(template_kwargs):
    request = {
        'messages': [{'role': 'user', 'content': 'Continue with the tool call.'}],
        'reasoning_effort': 'none',
        'enable_thinking': True,
        'max_tokens': 128,
    }
    if template_kwargs is not None:
        request['chat_template_kwargs'] = template_kwargs
    forwarded = json.loads(campaign_request_body('/v1/chat/completions', json.dumps(request).encode()))
    assert forwarded['enable_thinking'] is False
    assert forwarded['reasoning_effort'] == 'low'  # valid Qwen vocabulary
    assert forwarded['max_tokens'] == 128
    if template_kwargs is not None:
        assert forwarded['chat_template_kwargs'] == {**template_kwargs, 'enable_thinking': False}
    # The override belongs only to this request; normal subsequent calls retain
    # the server's normal thinking mode.
    normal = json.loads(campaign_request_body('/v1/chat/completions', b'{}'))
    assert 'enable_thinking' not in normal
    assert 'chat_template_kwargs' not in normal


def test_read_compaction_is_explicit_model_only_and_logged_without_content(capsys):
    from bin.read_loop_context import compact_unchanged_reads
    def pair(identity, output):
        return [{'role': 'assistant', 'content': None, 'tool_calls': [
            {'id': identity, 'function': {'name': 'read_file', 'arguments': '{"path":"a"}'}}]},
            {'role': 'tool', 'tool_call_id': identity, 'content': json.dumps(output)}]
    messages = pair('first', {'content': 'private original contents'}) + pair('second', {
        'status': 'unchanged', 'dedup': True, 'content_returned': False, 'path': 'a'})
    body = json.dumps({'messages': messages, 'model': 'laguna'}).encode()
    assert json.loads(campaign_request_body('/v1/chat/completions', body))['messages'] == messages
    assert capsys.readouterr().out == ''
    modified = json.loads(campaign_request_body('/v1/chat/completions', body, compact_reads=True))
    assert modified['messages'] == compact_unchanged_reads(messages)[0]
    assert json.loads(body)['messages'] == messages
    log = capsys.readouterr().out
    assert 'private original contents' not in log
    assert json.loads(log)['removed_exchanges'] == 1
    assert len(json.loads(log)['request_sha256']) == 64


def test_host_thinking_trial_preserves_budget_and_reasoning_off_recovery():
    payload = {"model": "llm-default", "max_tokens": 321,
               "chat_template_kwargs": {"custom": "kept", "enable_thinking": False}}
    forwarded = json.loads(campaign_request_body(
        "/v1/chat/completions", json.dumps(payload).encode(), enable_thinking=True))
    assert forwarded["enable_thinking"] is True
    assert forwarded["chat_template_kwargs"] == {"custom": "kept", "enable_thinking": True}
    assert forwarded["max_tokens"] == 321
    payload["reasoning_effort"] = "none"
    recovery = json.loads(campaign_request_body(
        "/v1/chat/completions", json.dumps(payload).encode(), enable_thinking=True))
    assert recovery["enable_thinking"] is False
    assert recovery["chat_template_kwargs"]["enable_thinking"] is False
    assert recovery["max_tokens"] == 321
    default = json.loads(campaign_request_body("/v1/chat/completions", b'{}'))
    assert "enable_thinking" not in default
    assert "chat_template_kwargs" not in default


def test_thinking_trial_rejects_invalid_template_options():
    with pytest.raises(ValueError, match="chat_template_kwargs"):
        campaign_request_body("/v1/chat/completions", b'{"chat_template_kwargs":[]}',
                              enable_thinking=True)


@pytest.mark.parametrize('effort', ['low', 'medium', 'high'])
def test_host_reasoning_trial_controls_effort_without_increasing_budget(effort):
    payload = b'{"reasoning_effort":"high","max_tokens":321}'
    result = json.loads(campaign_request_body('/v1/chat/completions', payload,
                                              reasoning_effort=effort))
    assert result['reasoning_effort'] == effort
    assert result['max_tokens'] == 321
    recovery = json.loads(campaign_request_body('/v1/chat/completions',
        b'{"reasoning_effort":"none","max_tokens":321}', reasoning_effort=effort,
        enable_thinking=True))
    assert recovery['reasoning_effort'] == 'low'
    assert recovery['enable_thinking'] is False
    assert recovery['max_tokens'] == 321


@pytest.mark.parametrize('effort', ['', 'none', 'unlimited', None, True])
def test_invalid_host_reasoning_trial_is_rejected(effort):
    with pytest.raises(ValueError, match='host reasoning effort'):
        campaign_request_body('/v1/chat/completions', b'{}', reasoning_effort=effort)
