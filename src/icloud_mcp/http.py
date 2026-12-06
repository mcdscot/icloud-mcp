"""Internet-facing Streamable HTTP transport, protected by a single API key.

Env:
  MCP_API_KEY   required; clients send `Authorization: Bearer <key>` (or `X-API-Key: <key>`)
  PORT          listen port (default 8080)
"""

from __future__ import annotations

import hmac
import json
import os
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .server import server

MCP_PATH = "/mcp"

_LOCAL_ORIGINS = frozenset({"localhost", "127.0.0.1", "::1"})
_SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
)


def _is_origin_allowed(headers: dict[bytes, bytes]) -> bool:
    """Allow non-browser requests (no Origin), localhost, or same-host browser Origins."""
    raw_origin = headers.get(b"origin")
    if not raw_origin:
        return True
    try:
        origin_host = (urlsplit(raw_origin.decode("latin-1").strip()).hostname or "").lower()
    except ValueError:
        return False
    if not origin_host:
        return False
    if origin_host in _LOCAL_ORIGINS:
        return True
    raw_host = headers.get(b"host", b"").decode("latin-1").strip().lower()
    if raw_host:
        request_host = (urlsplit(f"//{raw_host}").hostname or "").lower()
        if request_host and origin_host == request_host:
            return True
    return False


def _with_security_headers(send: Send) -> Send:
    async def wrapped(message: Message) -> None:
        if message["type"] == "http.response.start":
            existing = list(message.get("headers", []))
            present = {k.lower() for k, _ in existing}
            for k, v in _SECURITY_HEADERS:
                if k not in present:
                    existing.append((k, v))
            message = {**message, "headers": existing}
        await send(message)

    return wrapped


class ApiKeyMiddleware:
    """Reject every HTTP request without the API key, except GET /healthz."""

    def __init__(self, app: ASGIApp, api_key: str) -> None:
        self.app = app
        self.api_key = api_key.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)  # lifespan
            return
        if scope["path"] == "/healthz":
            await _respond(send, 200, {"ok": True})
            return
        headers = {k.lower(): v for k, v in scope["headers"]}
        if not _is_origin_allowed(headers):
            await _respond(send, 403, {"error": "Forbidden origin."})
            return
        supplied = b""
        auth = headers.get(b"authorization", b"")
        if auth[:7].lower() == b"bearer ":
            supplied = auth[7:].strip()
        elif b"x-api-key" in headers:
            supplied = headers[b"x-api-key"].strip()
        if not supplied or not hmac.compare_digest(supplied, self.api_key):
            await _respond(
                send,
                401,
                {"error": "Missing or invalid API key. Send 'Authorization: Bearer <key>'."},
                extra=[(b"www-authenticate", b'Bearer realm="icloud-mcp"')],
            )
            return
        if scope["path"] in ("", "/"):
            # Serve MCP on the bare domain too, so clients can be given just the host.
            scope = dict(scope, path=MCP_PATH, raw_path=MCP_PATH.encode())
        await self.app(scope, receive, _with_security_headers(send))


async def _respond(send: Send, status: int, body: dict[str, Any], extra: list[tuple[bytes, bytes]] | None = None) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
            + list(_SECURITY_HEADERS)
            + (extra or []),
        }
    )
    await send({"type": "http.response.body", "body": payload})


def build_app(api_key: str) -> ASGIApp:
    if len(api_key) < 32:
        raise SystemExit("MCP_API_KEY must be at least 32 characters.")
    inner = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
    )
    return ApiKeyMiddleware(inner, api_key)


def run() -> None:
    api_key = os.environ.get("MCP_API_KEY", "")
    if not api_key:
        raise SystemExit("Set MCP_API_KEY before starting the HTTP server.")
    uvicorn.run(build_app(api_key), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), proxy_headers=True)
