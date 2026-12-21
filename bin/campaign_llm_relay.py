#!/usr/bin/env python3
"""Secret-holding loopback relay for campaign microVM LLM requests.

Reached via QEMU's 10.0.2.2; accepts only the OpenAI-compatible ``/v1`` surface, discards
caller authorization, attaches the host credential when the upstream needs one, and
exits through the campaign egress proxy. ``llm.example.com`` is intentionally keyless.
"""

from __future__ import annotations

import json
import os
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

MAX_REQUEST_BYTES = 8 * 1024 * 1024
CAMPAIGN_MAX_TOKENS = 65_536
CAMPAIGN_CONTEXT_LENGTH = 1_048_576
MAX_MODEL_ID_BYTES = 512
CAMPAIGN_REASONING_EFFORT = "low"


_HOP_BY_HOP_HEADERS = frozenset({
    "connection", "content-encoding", "content-length", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade",
})


def canonical_request_path(method: str, request_target: str) -> str:
    """Return the one allowed origin-form path for ``method``.

    The request target is untrusted guest input. In particular, a query string
    must not turn the chat endpoint into a second path that bypasses the
    campaign generation contract.
    """
    parsed = urlsplit(request_target)
    if (
        request_target != parsed.path
        or parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("campaign LLM relay request target must be one exact path")
    allowed = {
        ("GET", "/v1/models"),
        ("POST", "/v1/chat/completions"),
    }
    candidate = (method.upper(), parsed.path)
    if candidate not in allowed:
        raise ValueError(
            "campaign LLM relay exposes only GET /v1/models and "
            "POST /v1/chat/completions"
        )
    return parsed.path


def upstream_url(base: str, request_path: str) -> str:
    parsed = urlsplit(base)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("CAMPAIGN_LLM_UPSTREAM must be one HTTPS origin") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("CAMPAIGN_LLM_UPSTREAM must be one HTTPS origin")
    if request_path not in {"/v1/models", "/v1/chat/completions"}:
        raise ValueError("campaign LLM relay request path is not allowlisted")
    return base.rstrip("/") + request_path


def relay_headers(request_headers, api_key: str) -> dict[str, str]:
    """Build the complete upstream allowlist; caller auth never crosses it."""
    headers = {
        "Accept": request_headers.get("Accept", "application/json"),
        "Accept-Encoding": "identity",
        "Content-Type": request_headers.get("Content-Type", "application/json"),
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def campaign_models_body(model: str) -> bytes:
    """Return the one host-owned model catalogue consumed by Hermes."""
    encoded = model.encode("utf-8")
    if (
        not model
        or model != model.strip()
        or len(encoded) > MAX_MODEL_ID_BYTES
        or not model.isprintable()
    ):
        raise ValueError("CAMPAIGN_LLM_MODEL must be one bounded printable model id")
    return json.dumps(
        {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "owned_by": "data-tournaments",
                    "created": 0,
                    "context_length": CAMPAIGN_CONTEXT_LENGTH,
                    "max_completion_tokens": CAMPAIGN_MAX_TOKENS,
                }
            ],
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def campaign_request_body(
    request_path: str, body: bytes, *, auxiliary_max_tokens: int | None = None,
    compact_reads: bool = False, enable_thinking: bool = False,
    reasoning_effort: str = CAMPAIGN_REASONING_EFFORT,
) -> bytes:
    """Apply the campaign-only generation contract at the trusted boundary."""
    if request_path != "/v1/chat/completions":
        return body
    if reasoning_effort not in ("low", "medium", "high"):
        raise ValueError("host reasoning effort must be low, medium, or high")
    if auxiliary_max_tokens is not None and (
        type(auxiliary_max_tokens) is not int
        or not 1 <= auxiliary_max_tokens < CAMPAIGN_CONTEXT_LENGTH
    ):
        raise ValueError("auxiliary output limit must fit the configured context")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("chat completion body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("chat completion body must be a JSON object")
    for field in ("max_tokens", "max_completion_tokens"):
        value = payload.get(field)
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError(f"{field} must be a non-negative integer or null")
    # Match upstream alias precedence without inflating a caller's output budget:
    # a near-full prompt may leave only a few tokens in the shared context window.
    requested = payload.pop("max_completion_tokens", None)
    if requested is None:
        requested = payload.get("max_tokens")
    limit = CAMPAIGN_MAX_TOKENS
    messages = payload.get("messages")
    # Hermes compression uses one user message and no tools. The recovery
    # provider can reserve more output for that shape without increasing the
    # normal tool conversation budget. This is a resource policy, not an
    # authentication boundary; explicit smaller caller budgets still win.
    if (
        auxiliary_max_tokens is not None
        and isinstance(messages, list)
        and len(messages) == 1
        and isinstance(messages[0], dict)
        and messages[0].get("role") == "user"
        and isinstance(messages[0].get("content"), str)
        and not payload.get("tools")
        and not payload.get("functions")
    ):
        limit = auxiliary_max_tokens
    payload["max_tokens"] = (
        limit
        if requested is None
        else min(limit, max(1, requested))
    )
    # Hermes uses a one-shot reasoning-off retry when reasoning alone consumes
    # the output budget. Qwen accepts enable_thinking=false, not effort=none.
    # Preserve that recovery request instead of silently enabling thinking again.
    if enable_thinking and payload.get("reasoning_effort") != "none":
        payload["enable_thinking"] = True
        template_kwargs = payload.setdefault("chat_template_kwargs", {})
        if not isinstance(template_kwargs, dict):
            raise ValueError("chat_template_kwargs must be an object")
        template_kwargs["enable_thinking"] = True
    if payload.get("reasoning_effort") == "none":
        payload["enable_thinking"] = False
        template_kwargs = payload.get("chat_template_kwargs")
        if isinstance(template_kwargs, dict):
            template_kwargs["enable_thinking"] = False
    payload["reasoning_effort"] = (CAMPAIGN_REASONING_EFFORT
        if payload.get("reasoning_effort") == "none" else reasoning_effort)
    if compact_reads:
        from bin.read_loop_context import compact_unchanged_reads
        original = payload.get('messages')
        compacted, removed = compact_unchanged_reads(original)
        if removed:
            payload['messages'] = compacted
            print(json.dumps({'event': 'unchanged_reads_compacted', 'removed_exchanges': removed,
                              'request_sha256': hashlib.sha256(body).hexdigest()}), flush=True)
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


class RelayHandler(BaseHTTPRequestHandler):
    server_version = "campaign-llm-relay/1"

    def do_GET(self) -> None:
        self._relay(b"")

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400, "invalid Content-Length")
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self.send_error(413, "request body too large")
            return
        self._relay(self.rfile.read(length))

    def _relay(self, body: bytes) -> None:
        upstream = os.environ.get("CAMPAIGN_LLM_UPSTREAM", "").strip()
        api_key = os.environ.get("LLM_HJKL_API_KEY", "").strip()
        proxy = os.environ.get("CAMPAIGN_EGRESS_PROXY", "").strip()
        if not upstream or not proxy:
            self.send_error(503, "relay is not configured")
            return
        if self.command == "GET" and self.path == "/v1/models":
            model = os.environ.get("CAMPAIGN_LLM_MODEL", "")
            try:
                response = campaign_models_body(model)
            except ValueError as exc:
                self.send_error(503, str(exc))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(response)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            return

        response_started = False
        try:
            request_path = canonical_request_path(self.command, self.path)
            body = campaign_request_body(request_path, body,
                compact_reads=os.environ.get('CAMPAIGN_COMPACT_UNCHANGED_READS') == '1',
                enable_thinking=os.environ.get('CAMPAIGN_ENABLE_THINKING') == '1',
                reasoning_effort=os.environ.get('CAMPAIGN_LLM_REASONING_EFFORT', CAMPAIGN_REASONING_EFFORT))
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        try:
            target = upstream_url(upstream, request_path)
            headers = relay_headers(self.headers, api_key)
            with (
                httpx.Client(proxy=proxy, timeout=900.0) as client,
                client.stream(
                    self.command, target, headers=headers, content=body or None
                ) as response,
            ):
                self.send_response(response.status_code)
                for name, value in response.headers.items():
                    if name.lower() not in _HOP_BY_HOP_HEADERS:
                        self.send_header(name, value)
                # HTTP/1.0 close framing works for both JSON and SSE without
                # buffering the body merely to calculate Content-Length.
                self.send_header("Connection", "close")
                self.end_headers()
                response_started = True
                for chunk in response.iter_raw():
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except ValueError as exc:
            self.send_error(404, str(exc))
        except httpx.HTTPError as exc:
            if response_started:
                # Headers are already on the wire; terminate this response so
                # the client observes a truncated stream instead of a false 200.
                self.close_connection = True
                self.log_error("upstream stream failed: %s", type(exc).__name__)
            else:
                self.send_error(502, f"upstream request failed: {type(exc).__name__}")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True


def main() -> int:
    port = int(os.environ.get("CAMPAIGN_LLM_RELAY_PORT", "18444"))
    if port < 1 or port > 65535:
        raise ValueError("CAMPAIGN_LLM_RELAY_PORT is out of range")
    server = ThreadingHTTPServer(("127.0.0.1", port), RelayHandler)
    print(json.dumps({"listen": f"127.0.0.1:{port}", "surface": "/v1"}), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
