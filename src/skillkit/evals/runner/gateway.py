"""Restricted inference gateway for the isolated evaluator (Inc 3d).

The evaluator may reach exactly one service: this gateway, which exposes a fixed
allowlist of routes and models and forwards only a validated JSON body to one
fixed upstream. NGINX alone cannot do this, so validation lives here.

Everything the agent controls is untrusted: request headers are discarded, the
body is size-bounded and schema-checked, unknown fields are rejected rather than
forwarded, duplicate JSON keys are refused, and model-list responses are built
from trusted configuration instead of proxied. Upstream failures collapse into a
sanitized error that never echoes upstream text or internal addresses.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTH_PATH = "/health"
MODELS_PATH = "/v1/models"
CHAT_PATH = "/v1/chat/completions"
DEFAULT_MAX_TOKENS = 8192

# Top-level chat fields the gateway will forward. Anything else is rejected, so a
# backend feature the gateway does not understand can never be requested.
ALLOWED_FIELDS = frozenset(
    {
        "model",
        "messages",
        "stream",
        "stream_options",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "top_k",
        "stop",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "logprobs",
        "top_logprobs",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "user",
    }
)

# Fields that make a backend fetch a resource on the caller's behalf.
FETCHING_FIELDS = frozenset(
    {"image_url", "audio_url", "video_url", "file", "file_id", "input_file", "url", "uri", "source"}
)

ALLOWED_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
ALLOWED_PART_TYPES = frozenset({"text"})

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:#@-]{0,127}$")
_UPSTREAM_RE = re.compile(r"^http://[A-Za-z0-9][A-Za-z0-9.-]*(?::\d{1,5})?(/[A-Za-z0-9._/-]*)?$")


class GatewayConfigError(ValueError):
    """Raised when the gateway configuration itself is unsafe."""


class GatewayRequestError(Exception):
    """A rejected request; carries only a status and a safe message."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class GatewayConfig:
    """Trusted gateway policy; every value comes from the controller."""

    allowed_models: tuple[str, ...]
    upstream_url: str
    max_body_bytes: int = 16 * 1024**2
    max_tokens_cap: int = DEFAULT_MAX_TOKENS
    upstream_timeout_s: float = 600.0
    max_concurrent: int = 4

    def validated(self) -> GatewayConfig:
        if not self.allowed_models or any(not _MODEL_NAME_RE.fullmatch(m) for m in self.allowed_models):
            raise GatewayConfigError("allowed_models must be a non-empty list of safe model names")
        if (
            not _UPSTREAM_RE.fullmatch(self.upstream_url)
            or "?" in self.upstream_url
            or "#" in self.upstream_url
            or "@" in self.upstream_url
        ):
            raise GatewayConfigError("upstream_url must be a fixed http(s) URL without credentials or query")
        if self.max_body_bytes <= 0 or self.max_tokens_cap <= 0 or self.max_concurrent <= 0:
            raise GatewayConfigError("gateway limits must be positive")
        return self


@dataclass(frozen=True)
class UpstreamResponse:
    """A streamed upstream response; chunks are forwarded as they arrive."""

    status: int
    content_type: str
    chunks: Iterator[bytes]


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    seen: set[str] = set()
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in seen:
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, f"duplicate field {key!r}")
        seen.add(key)
        result[key] = value
    return result


def _reject_fetching(value: object, field_name: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FETCHING_FIELDS:
                raise GatewayRequestError(HTTPStatus.BAD_REQUEST, f"field {key!r} requests server-side resource access")
            _reject_fetching(item, key)
    elif isinstance(value, list):
        for item in value:
            _reject_fetching(item, field_name)


def _validate_tool_schema(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"properties", "patternProperties", "$defs", "definitions"} and isinstance(item, dict):
                for schema in item.values():
                    _validate_tool_schema(schema)
            elif key in FETCHING_FIELDS or key in {"$id", "$schema"}:
                raise GatewayRequestError(HTTPStatus.BAD_REQUEST, f"field {key!r} is not supported in tool schemas")
            elif key in {"$ref", "$dynamicRef", "$recursiveRef"}:
                if not isinstance(item, str) or not (item == "#" or item.startswith("#/")):
                    raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "external schema references are not supported")
            else:
                _validate_tool_schema(item)
    elif isinstance(value, list):
        for item in value:
            _validate_tool_schema(item)


def _validate_tools(tools: object) -> None:
    if not isinstance(tools, list):
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "tools must be a list")
    for tool in tools:
        if not isinstance(tool, dict) or set(tool) != {"type", "function"} or tool["type"] != "function":
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "only function tools are supported")
        function = tool["function"]
        if (
            not isinstance(function, dict)
            or set(function) - {"name", "description", "parameters", "strict"}
            or not isinstance(function.get("name"), str)
            or ("description" in function and not isinstance(function["description"], str))
            or ("strict" in function and not isinstance(function["strict"], bool))
            or ("parameters" in function and not isinstance(function["parameters"], dict))
        ):
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "invalid function tool")
        if "parameters" in function:
            _validate_tool_schema(function["parameters"])


def _validate_content(content: object) -> None:
    if content is None or isinstance(content, str):
        return
    if not isinstance(content, list):
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "message content must be a string or a list")
    for part in content:
        if not isinstance(part, dict):
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "content parts must be objects")
        if part.get("type") not in ALLOWED_PART_TYPES:
            raise GatewayRequestError(
                HTTPStatus.BAD_REQUEST, f"content part type {part.get('type')!r} is not supported"
            )
        if not isinstance(part.get("text"), str):
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "text parts require a string 'text'")


def _validate_messages(messages: object) -> None:
    if not isinstance(messages, list) or not messages:
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "messages must be a non-empty list")
    for message in messages:
        if not isinstance(message, dict):
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "each message must be an object")
        if message.get("role") not in ALLOWED_ROLES:
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "unsupported message role")
        if "content" not in message and "tool_calls" not in message:
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "message requires content or tool_calls")
        _validate_content(message.get("content"))


def validate_chat(payload: object, cfg: GatewayConfig) -> dict[str, object]:
    """Validate one chat request against trusted policy; return what to forward."""
    if not isinstance(payload, dict):
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
    unknown = sorted(set(payload) - ALLOWED_FIELDS)
    if unknown:
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, f"unsupported field {unknown[0]!r}")
    _reject_fetching({key: value for key, value in payload.items() if key != "tools"})
    if "tools" in payload:
        _validate_tools(payload["tools"])
    model = payload.get("model")
    if not isinstance(model, str):
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "model is required and must be a string")
    _validate_messages(payload.get("messages"))
    if model not in cfg.allowed_models:
        raise GatewayRequestError(HTTPStatus.FORBIDDEN, "model is not on the allowlist")
    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "stream must be a boolean")
    if "stream_options" in payload:
        options = payload["stream_options"]
        if (
            not stream
            or not isinstance(options, dict)
            or set(options) - {"include_usage"}
            or ("include_usage" in options and not isinstance(options["include_usage"], bool))
        ):
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "unsupported stream options")
    for key in ("max_tokens", "max_completion_tokens"):
        if key in payload:
            value = payload[key]
            if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= cfg.max_tokens_cap:
                raise GatewayRequestError(HTTPStatus.BAD_REQUEST, f"{key} must be an integer within the configured cap")
    forwarded = {
        key: value
        for key, value in payload.items()
        if key in ALLOWED_FIELDS and key not in {"max_tokens", "max_completion_tokens"}
    }
    if "max_tokens" in payload:
        forwarded["max_tokens"] = payload["max_tokens"]
    elif "max_completion_tokens" in payload:
        forwarded["max_completion_tokens"] = payload["max_completion_tokens"]
    forwarded["stream"] = stream
    return forwarded


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_post_chat(cfg: GatewayConfig, body: dict[str, object], *, stream: bool) -> UpstreamResponse:
    """POST the validated body to the one fixed upstream and stream the reply."""
    request = urllib.request.Request(
        cfg.upstream_url + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        response = opener.open(request, timeout=cfg.upstream_timeout_s)
    except urllib.error.HTTPError as err:
        err.close()
        raise GatewayRequestError(HTTPStatus.BAD_GATEWAY, "upstream rejected the request") from err
    except OSError as err:
        raise GatewayRequestError(HTTPStatus.BAD_GATEWAY, "upstream is unavailable") from err
    content_type = response.headers.get("Content-Type", "application/json")
    return UpstreamResponse(HTTPStatus.OK, content_type, iter(lambda: response.read(8192), b""))


@dataclass
class _State:
    config: GatewayConfig
    post_chat: Callable[..., UpstreamResponse]
    log: Callable[[dict[str, object]], None]
    slots: threading.BoundedSemaphore = field(init=False)

    def __post_init__(self) -> None:
        self.slots = threading.BoundedSemaphore(self.config.max_concurrent)


def _error_body(status: int, message: str) -> bytes:
    return json.dumps({"error": {"code": status, "type": "gateway_error", "message": message}}).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: _State

    def log_message(self, format: str, *args: object) -> None:
        """Suppress the default access log; the structured decision log replaces it."""

    def _send_json(self, status: int, payload: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _reject(self, status: int, message: str, route: str) -> None:
        self.state.log({"event": "gateway", "route": route, "decision": "reject", "status": int(status)})
        self._send_json(status, _error_body(int(status), message))

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise GatewayRequestError(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required")
        try:
            length = int(raw_length)
        except ValueError as err:
            raise GatewayRequestError(HTTPStatus.BAD_REQUEST, "Content-Length is invalid") from err
        if length <= 0 or length > self.state.config.max_body_bytes:
            raise GatewayRequestError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body is too large")
        return self.rfile.read(length)

    def do_GET(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        if urllib.parse.urlsplit(self.path).query:
            self._reject(HTTPStatus.BAD_REQUEST, "query parameters are not supported", route)
            return
        if route == HEALTH_PATH:
            self._send_json(HTTPStatus.OK, b"OK\n", "text/plain; charset=utf-8")
            return
        if route == MODELS_PATH:
            payload = {
                "object": "list",
                "data": [
                    {"id": model, "object": "model", "owned_by": "skillkit"}
                    for model in self.state.config.allowed_models
                ],
            }
            self.state.log({"event": "gateway", "route": route, "decision": "allow", "status": 200})
            self._send_json(HTTPStatus.OK, json.dumps(payload).encode("utf-8"))
            return
        if route == CHAT_PATH:
            self._reject(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed", route)
            return
        self._reject(HTTPStatus.FORBIDDEN, "route is not allowed", route)

    def do_POST(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        if urllib.parse.urlsplit(self.path).query:
            self._reject(HTTPStatus.BAD_REQUEST, "query parameters are not supported", route)
            return
        if route != CHAT_PATH:
            status = HTTPStatus.METHOD_NOT_ALLOWED if route == MODELS_PATH else HTTPStatus.FORBIDDEN
            self._reject(status, "route is not allowed", route)
            return
        self._handle_chat(route)

    def _handle_chat(self, route: str) -> None:
        try:
            raw = self._read_body()
            payload = json.loads(raw, object_pairs_hook=_pairs)
            forwarded = validate_chat(payload, self.state.config)
        except json.JSONDecodeError:
            self._reject(HTTPStatus.BAD_REQUEST, "body is not valid JSON", route)
            return
        except GatewayRequestError as err:
            self._reject(err.status, err.message, route)
            return
        if not self.state.slots.acquire(blocking=False):
            self._reject(HTTPStatus.TOO_MANY_REQUESTS, "too many concurrent requests", route)
            return
        try:
            stream = bool(forwarded.get("stream"))
            response = self.state.post_chat(self.state.config, forwarded, stream=stream)
            if response.status >= 400:
                self._reject(HTTPStatus.BAD_GATEWAY, "upstream rejected the request", route)
                return
            self.state.log(
                {
                    "event": "gateway",
                    "route": route,
                    "decision": "allow",
                    "status": int(response.status),
                    "model": forwarded.get("model"),
                    "stream": stream,
                }
            )
            if stream:
                self._stream(response.chunks)
            else:
                self._send_json(response.status, b"".join(response.chunks), response.content_type)
        except GatewayRequestError as err:
            self._reject(err.status, err.message, route)
        except OSError:
            self._reject(HTTPStatus.BAD_GATEWAY, "upstream is unavailable", route)
        finally:
            self.state.slots.release()

    def _stream(self, chunks: Iterator[bytes]) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        for chunk in chunks:
            if not chunk:
                continue
            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def make_server(
    config: GatewayConfig,
    *,
    post_chat: Callable[..., UpstreamResponse] | None = None,
    log: Callable[[dict[str, object]], None] | None = None,
    host: str = "0.0.0.0",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Build the gateway server; ``post_chat`` and ``log`` are injectable for tests."""
    config = config.validated()
    state = _State(
        config=config,
        post_chat=post_chat or urllib_post_chat,
        log=log or (lambda entry: None),
    )
    handler = type("_BoundHandler", (_Handler,), {"state": state})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def serve(config: GatewayConfig, *, host: str = "0.0.0.0", port: int = 8080) -> None:
    """Run the gateway until interrupted, logging decisions as JSON lines."""
    import sys

    def emit(entry: Mapping[str, object]) -> None:
        sys.stderr.write(json.dumps(dict(entry), sort_keys=True) + "\n")
        sys.stderr.flush()

    server = make_server(config, log=emit, host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> None:
    """Run the gateway with a literal upstream and an explicit model allowlist."""
    import argparse
    import ipaddress

    parser = argparse.ArgumentParser(prog="skillkit-gateway")
    parser.add_argument("--upstream-ip", required=True, type=ipaddress.IPv4Address)
    parser.add_argument("--upstream-port", required=True, type=int)
    parser.add_argument("--model", required=True)
    args = parser.parse_args(argv)
    if not 0 < args.upstream_port < 65536:
        parser.error("upstream port must be between 1 and 65535")
    try:
        config = GatewayConfig(
            allowed_models=(args.model,),
            upstream_url=f"http://{args.upstream_ip}:{args.upstream_port}/v1",
        ).validated()
    except GatewayConfigError as err:
        parser.error(str(err))
    serve(config)


if __name__ == "__main__":
    main()
