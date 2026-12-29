"""Tests for skillkit.evals.runner.gateway: the restricted inference gateway.

Every test binds a loopback server on an ephemeral port and injects a fake
upstream, so no external network or real model is used.
"""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Self

import pytest
from model_constants import LOCAL_NAME

from skillkit.evals.runner import gateway
from skillkit.evals.runner.gateway import GatewayConfig, UpstreamResponse

ALLOWED = (LOCAL_NAME,)


def config(**overrides: object) -> GatewayConfig:
    base = GatewayConfig(
        allowed_models=ALLOWED,
        upstream_url="http://192.168.65.254:1235/v1",
        max_body_bytes=4096,
        max_tokens_cap=64,
        upstream_timeout_s=5.0,
        max_concurrent=2,
    )
    return replace(base, **overrides)


class Server:
    def __init__(self, cfg: GatewayConfig, post_chat=None, log: list | None = None) -> None:
        self.calls: list[dict] = []
        self.log = log if log is not None else []
        self.server = gateway.make_server(
            cfg,
            post_chat=post_chat or self.default_upstream,
            log=self.log.append,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def default_upstream(self, cfg: GatewayConfig, body: dict, *, stream: bool):
        self.calls.append({"body": body, "stream": stream})
        if stream:
            return UpstreamResponse(200, "text/event-stream", iter([b"data: ok\n\n", b"data: [DONE]\n\n"]))
        return UpstreamResponse(200, "application/json", iter([json.dumps({"id": "x"}).encode()]))

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()


def chat(model: str = LOCAL_NAME, **fields: object) -> bytes:
    payload = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
    payload.update(fields)
    return json.dumps(payload).encode()


def error_status(body: bytes) -> int:
    return int(json.loads(body)["error"]["code"])


def test_health_and_route_policy() -> None:
    with Server(config()) as server:
        status, headers, body = server.request("GET", "/health")
        assert status == 200 and headers["Content-Type"].startswith("text/plain")

        status, _, body = server.request("GET", "/v1/chat/completions")
        assert status == 405 and error_status(body) == 405

        status, _, body = server.request("POST", "/v1/models")
        assert status == 405

        for path in ("/", "/v1/completions", "/v1/embeddings", "/admin", "/v1/models/../secrets"):
            status, _, body = server.request("GET", path)
            assert status in (403, 404), path
            assert b"192.168" not in body and b"/etc/" not in body

        status, _, _ = server.request("GET", "/v1/models?limit=1")
        assert status == 400


def test_model_list_is_static_and_sanitized() -> None:
    with Server(config()) as server:
        status, headers, body = server.request("GET", "/v1/models")
        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        payload = json.loads(body)
        assert [item["id"] for item in payload["data"]] == list(ALLOWED)
        assert set(payload["data"][0]) <= {"id", "object", "owned_by", "created"}
        for leaked in ("path", "command", "preset", "port", "C:\\", "/home/"):
            assert leaked.encode() not in body
        assert server.calls == []


def duplicate_model_key_body() -> bytes:
    """A request whose JSON payload repeats the ``model`` key (raw bytes, not
    expressible as a Python dict)."""
    return b'{"model": "%s", "model": "other", "messages": []}' % LOCAL_NAME.encode()


def model_only_body() -> bytes:
    """A request that carries the allowed model but no ``messages`` key."""
    return b'{"model": "%s"}' % LOCAL_NAME.encode()


@pytest.mark.parametrize(
    "body",
    [
        b"{",
        b"[]",
        duplicate_model_key_body(),
        b'{"messages": [{"role": "user", "content": "hi"}]}',
        model_only_body(),
        chat(messages=[{"role": "user"}]),
        chat(messages=[{"role": "user", "content": 5}]),
        chat(messages=[{"role": "user", "content": "hi"}], n=2),
        chat(messages=[{"role": "user", "content": "hi"}], max_tokens=9999),
        chat(messages=[{"role": "user", "content": "hi"}], stream="yes"),
        chat(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://x/y.png"}}]}]),
        chat(messages=[{"role": "user", "content": [{"type": "file", "file": {"file_id": "f"}}]}]),
        chat(messages=[{"role": "user", "content": "hi"}], url="http://evil"),
        b"x" * 5000,
    ],
)
def test_invalid_requests_are_rejected_before_upstream(body: bytes) -> None:
    with Server(config()) as server:
        status, _, response = server.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})

        assert status in (400, 413)
        assert error_status(response) in (400, 413)
        assert server.calls == []
        assert b"192.168" not in response


def test_unknown_model_is_forbidden_before_upstream() -> None:
    with Server(config()) as server:
        status, _, response = server.request("POST", "/v1/chat/completions", chat(model="unknown"))

        assert status == 403
        assert error_status(response) == 403
        assert server.calls == []


def test_allowed_request_reaches_fixed_upstream_with_clean_body() -> None:
    with Server(config()) as server:
        body = chat(
            stream=False,
            max_tokens=16,
            temperature=0.2,
            tools=[{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
        )
        status, headers, response = server.request(
            "POST",
            "/v1/chat/completions",
            body,
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer secret",
                "Host": "evil.example",
                "X-Forwarded-For": "10.0.0.1",
            },
        )

        assert status == 200
        assert headers["Content-Type"].startswith("application/json")
        assert json.loads(response) == {"id": "x"}
        assert len(server.calls) == 1
        forwarded = server.calls[0]["body"]
        assert forwarded["model"] == LOCAL_NAME
        assert forwarded["tools"][0]["function"]["name"] == "read"
        assert "Authorization" not in json.dumps(forwarded)


def test_tool_schemas_can_describe_urls_without_allowing_resource_fetches() -> None:
    def tool(parameters: dict) -> list:
        return [{"type": "function", "function": {"name": "lookup", "parameters": parameters}}]

    with Server(config()) as server:
        schema = {"type": "object", "properties": {"url": {"type": "string"}}}
        status, _, _ = server.request("POST", "/v1/chat/completions", chat(tools=tool(schema)))
        assert status == 200
        assert server.calls[0]["body"]["tools"] == tool(schema)

        for unsafe in (
            {"url": "http://example.test/"},
            {"$ref": "http://example.test/schema"},
            {"$id": "http://example.test/schema"},
            {"properties": {"url": {"url": "http://example.test/"}}},
        ):
            status, _, _ = server.request("POST", "/v1/chat/completions", chat(tools=tool(unsafe)))
            assert status == 400
        status, _, _ = server.request("POST", "/v1/chat/completions", chat(tools=[{"type": "web_search"}]))
        assert status == 400
        assert len(server.calls) == 1


def test_streaming_passes_through_chunked() -> None:
    with Server(config()) as server:
        status, headers, response = server.request(
            "POST", "/v1/chat/completions", chat(stream=True), {"Content-Type": "application/json"}
        )

        assert status == 200
        assert headers["Content-Type"].startswith("text/event-stream")
        assert headers.get("Transfer-Encoding", "").lower() == "chunked"
        assert response == b"data: ok\n\ndata: [DONE]\n\n"
        assert server.calls[0]["stream"] is True


def test_stream_usage_option_is_forwarded_without_allowing_unknown_options() -> None:
    with Server(config()) as server:
        status, _, _ = server.request(
            "POST", "/v1/chat/completions", chat(stream=True, stream_options={"include_usage": True})
        )
        assert status == 200
        assert server.calls[0]["body"]["stream_options"] == {"include_usage": True}

        for options in ({"include_usage": "yes"}, {"unknown": True}, None, []):
            status, _, _ = server.request("POST", "/v1/chat/completions", chat(stream=True, stream_options=options))
            assert status == 400
        status, _, _ = server.request(
            "POST", "/v1/chat/completions", chat(stream=False, stream_options={"include_usage": True})
        )
        assert status == 400
        assert len(server.calls) == 1


def test_upstream_failure_is_sanitized() -> None:
    def failing(cfg: GatewayConfig, body: dict, *, stream: bool):
        raise OSError("connection refused to 192.168.65.254:1235")

    with Server(config(), post_chat=failing) as server:
        status, _, response = server.request("POST", "/v1/chat/completions", chat())

        assert status == 502
        assert error_status(response) == 502
        text = response.decode()
        assert "192.168" not in text and "refused" not in text
        assert "upstream" in text


def test_concurrency_limit_rejects_extra_requests() -> None:
    release = threading.Event()
    entered = threading.Event()

    def slow(cfg: GatewayConfig, body: dict, *, stream: bool):
        entered.set()
        release.wait(5)
        return UpstreamResponse(200, "application/json", iter([b"{}"]))

    with Server(config(max_concurrent=1), post_chat=slow) as server:
        results: list[int] = []

        def first() -> None:
            results.append(server.request("POST", "/v1/chat/completions", chat())[0])

        worker = threading.Thread(target=first, daemon=True)
        worker.start()
        assert entered.wait(5)
        status, _, _ = server.request("POST", "/v1/chat/completions", chat())
        assert status == 429
        release.set()
        worker.join(timeout=5)
        assert results == [200]


def test_decisions_are_logged_without_prompts() -> None:
    log: list[dict] = []
    with Server(config(), log=log) as server:
        server.request("POST", "/v1/chat/completions", chat(stream=False))
        server.request("POST", "/v1/chat/completions", b'{"model":"nope"}')

    assert [entry["decision"] for entry in log] == ["allow", "reject"]
    assert log[0]["route"] == "/v1/chat/completions"
    assert log[0]["model"] == LOCAL_NAME
    assert log[1]["status"] == 400
    assert "hi" not in json.dumps(log)


def test_upstream_url_must_be_fixed_http_without_redirects() -> None:
    for bad in ("https://evil.example/v1", "http://user:pw@host/v1", "file:///etc/passwd", "http://host/v1?x=1"):
        with pytest.raises(gateway.GatewayConfigError):
            config(upstream_url=bad).validated()


def test_upstream_redirect_is_rejected_without_following_it() -> None:
    redirected: list[bool] = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/unexpected")
            self.end_headers()

        def do_GET(self) -> None:
            redirected.append(True)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = config(upstream_url=f"http://127.0.0.1:{server.server_port}/v1")
        with pytest.raises(gateway.GatewayRequestError):
            gateway.urllib_post_chat(cfg, {"model": LOCAL_NAME}, stream=False)
        assert redirected == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reference_config_validates() -> None:
    config().validated()
    with pytest.raises(gateway.GatewayConfigError):
        config(allowed_models=()).validated()
    with pytest.raises(gateway.GatewayConfigError):
        config(max_body_bytes=0).validated()


def test_gateway_entrypoint_uses_configured_upstream_and_model(monkeypatch) -> None:
    started: list[GatewayConfig] = []
    monkeypatch.setattr(gateway, "serve", started.append)

    gateway.main(["--upstream-ip", "192.168.65.254", "--upstream-port", "1235", "--model", LOCAL_NAME])

    assert len(started) == 1
    assert started[0].upstream_url == "http://192.168.65.254:1235/v1"
    assert started[0].allowed_models == (LOCAL_NAME,)


def test_gateway_entrypoint_rejects_nonliteral_upstream(monkeypatch) -> None:
    started: list[GatewayConfig] = []
    monkeypatch.setattr(gateway, "serve", started.append)

    with pytest.raises(SystemExit):
        gateway.main(["--upstream-ip", "example.com", "--upstream-port", "1235", "--model", LOCAL_NAME])

    assert started == []
