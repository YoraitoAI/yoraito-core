"""Guard for a tool's HTTP API on 127.0.0.1.

A service on localhost is reachable by every website the user opens. Three
checks keep a website from reading someone's ledger through it:

1. **Host header allowlist.** DNS rebinding makes ``evil.example`` resolve to
   127.0.0.1, so the browser treats the daemon as same-origin with the attacker.
   The Host header still says ``evil.example``, so anything that is not our own
   loopback name and port is refused.
2. **Origin check.** Browsers send ``Origin`` on cross-site writes and fetches.
   Only the daemon's own pages are accepted. No CORS headers are ever sent, so a
   cross-origin page cannot read a response either.
3. **Per-install key.** Every API call needs the key (header) or, for the
   daemon's own pages, the session cookie derived from it. This also covers
   other OS users on a shared machine, who can reach 127.0.0.1 but cannot read
   this user's keychain.

Paths in ``open_paths`` skip check 3 only. They are for the health probe and
OAuth callbacks, which a browser reaches by navigation and which are protected
by their single-use ``state`` instead.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import installkey

SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-frame-options", b"DENY"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
]


def loopback_hosts(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


def loopback_origins(port: int) -> set[str]:
    return {f"http://{h}" for h in loopback_hosts(port)}


class LocalGuard:
    def __init__(
        self,
        app: ASGIApp,
        *,
        port: int,
        install_key: Callable[[], str],
        open_paths: Iterable[str] = ("/api/health",),
        open_prefixes: Iterable[str] = ("/oauth/",),
    ) -> None:
        self.app = app
        self.hosts = loopback_hosts(port)
        self.origins = loopback_origins(port)
        self.install_key = install_key
        self.open_paths = set(open_paths)
        self.open_prefixes = tuple(open_prefixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if headers.get("host", "").lower() not in self.hosts:
            await self._deny(scope, receive, send, 403, "host_not_allowed")
            return

        origin = headers.get("origin")
        if origin is not None and origin.lower() not in self.origins:
            await self._deny(scope, receive, send, 403, "origin_not_allowed")
            return

        path = scope.get("path", "")
        if path not in self.open_paths and not path.startswith(self.open_prefixes):
            if not self._authorized(headers):
                await self._deny(scope, receive, send, 401, "install_key_required")
                return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                existing = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in SECURITY_HEADERS if k not in existing]
                message = {**message, "headers": list(message.get("headers", [])) + extra}
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _authorized(self, headers: Headers) -> bool:
        key = self.install_key()
        if installkey.matches(key, headers.get(installkey.KEY_HEADER)):
            return True
        cookie = _cookie(headers.get("cookie", ""), installkey.SESSION_COOKIE)
        return installkey.matches(installkey.browser_session_token(key), cookie)

    @staticmethod
    async def _deny(scope: Scope, receive: Receive, send: Send, status: int, code: str) -> None:
        response = JSONResponse({"error": code}, status_code=status, headers=dict(
            (k.decode(), v.decode()) for k, v in SECURITY_HEADERS
        ))
        await response(scope, receive, send)


def _cookie(header: str, name: str) -> str | None:
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None
