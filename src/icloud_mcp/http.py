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

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from .server import server

MCP_PATH = "/mcp"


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
        headers = dict(scope["headers"])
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
        await self.app(scope, receive, send)


async def _respond(send: Send, status: int, body: dict[str, Any], extra: list[tuple[bytes, bytes]] | None = None) -> None:
    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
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
