"""OAuth ``state`` values and the pending-login registry.

``state`` does two jobs here. It is the anti-forgery token (single use, short
lived, checked by the daemon). It also tells a relay page or the hosted token
exchange which loopback port to send the browser back to, and, for the hosted
exchange, the public key to seal the tokens to.

Format: ``v1.<nonce>.<port>`` or ``v1.<nonce>.<port>.<public_key_b64url>``.
Nothing in it is secret. The nonce only works once, on the daemon that made it.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

STATE_TTL_SECONDS = 600


@dataclass(frozen=True)
class ParsedState:
    nonce: str
    port: int
    public_key: str | None


def make_state(nonce: str, port: int, public_key: str | None = None) -> str:
    _check_port(port)
    parts = ["v1", nonce, str(port)]
    if public_key:
        parts.append(public_key)
    return ".".join(parts)


def parse_state(state: str) -> ParsedState:
    parts = (state or "").split(".")
    if len(parts) not in (3, 4) or parts[0] != "v1" or not parts[1]:
        raise ValueError("malformed state")
    try:
        port = int(parts[2])
    except ValueError as exc:
        raise ValueError("malformed state") from exc
    _check_port(port)
    return ParsedState(nonce=parts[1], port=port, public_key=parts[3] if len(parts) == 4 else None)


def _check_port(port: int) -> None:
    if not 1024 <= port <= 65535:
        raise ValueError("port out of range")


def pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` for S256."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


@dataclass
class PendingLogin:
    provider: str
    created: float
    data: dict = field(default_factory=dict)


class PendingLogins:
    """Logins started on this daemon and not yet finished. In memory only."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, ttl: float = STATE_TTL_SECONDS) -> None:
        self._items: dict[str, PendingLogin] = {}
        self._lock = threading.Lock()
        self.clock = clock
        self.ttl = ttl

    def start(self, provider: str, **data) -> str:
        nonce = secrets.token_urlsafe(24).replace(".", "_")
        with self._lock:
            self._expire()
            self._items[nonce] = PendingLogin(provider=provider, created=self.clock(), data=data)
        return nonce

    def finish(self, nonce: str, provider: str) -> PendingLogin:
        """Consume a pending login. Raises ``KeyError`` if unknown, expired or used."""
        with self._lock:
            self._expire()
            item = self._items.pop(nonce, None)
        if item is None or item.provider != provider:
            raise KeyError("unknown or expired login")
        return item

    def _expire(self) -> None:
        now = self.clock()
        for nonce in [n for n, item in self._items.items() if now - item.created > self.ttl]:
            del self._items[nonce]
