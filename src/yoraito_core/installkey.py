"""The per-install key that guards a tool's local API.

Each install gets its own random key, kept in the keychain. Clients that are
not browsers (Excel Power Query, the CLI, an MCP host) send it in the
``X-Yoraito-Key`` header. Browser pages the tool serves itself use a cookie
derived from the key instead, see :func:`browser_session_token`.

Rotating the key invalidates every workbook query and browser session that
used the old one.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from .secretstore import SecretStore

KEY_HEADER = "x-yoraito-key"
SESSION_COOKIE = "yoraito_session"


def _entry(app: str) -> str:
    return f"{app}:install-key"


def load_or_create(store: SecretStore, app: str) -> str:
    key = store.get(_entry(app))
    if key:
        return key
    key = secrets.token_urlsafe(32)
    store.set(_entry(app), key)
    return key


def rotate(store: SecretStore, app: str) -> str:
    key = secrets.token_urlsafe(32)
    store.set(_entry(app), key)
    return key


def browser_session_token(install_key: str) -> str:
    """Cookie value for the tool's own browser pages.

    Derived from the install key so rotating the key also ends browser
    sessions, and so the cookie never equals the key itself.
    """
    return hmac.new(install_key.encode(), b"yoraito-browser-session-v1", hashlib.sha256).hexdigest()


def matches(expected: str, presented: str | None) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(expected.encode(), presented.encode())
