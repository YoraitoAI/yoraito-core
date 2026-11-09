"""Zoho Books login: OAuth 2.0 authorization code.

Facts from Zoho's developer docs (checked 10 Nov 2026):

* Standard OAuth 2.0: the app has a client id and client secret. The daemon
  holds the secret and talks to Zoho directly. No hosted token exchange needed
  (unlike QuickBooks' hosted mode), and no PKCE (unlike Xero desktop apps).
* Zoho has multiple data centers (US, EU, India, Australia, China, Japan).
  The authorization URL and token URL vary by region. The user picks their
  region during setup, or it is detected from the token response's api_domain.
* Access tokens last 1 hour. Refresh tokens do not expire (they are long-lived).
* Scopes are comma-separated.
* Every API call needs the ``organization_id`` as a query parameter.
* Zoho supports multi-DC: the app is registered once, and the user's data
  center is determined at login time via the ``api_domain`` field in the token
  response.

Because refresh tokens are long-lived, they are stored in the keychain.
Access tokens are kept in memory (they last an hour).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Protocol
from urllib.parse import urlencode

import httpx

from ...secretstore import SecretStore

# Zoho's OAuth endpoints (US data center). Other regions use different domains.
AUTHORIZE_URL = "https://accounts.zoho.com/oauth/v2/auth"
TOKEN_URL = "https://accounts.zoho.com/oauth/v2/token"
REVOKE_URL = "https://accounts.zoho.com/oauth/v2/token/revoke"

# Scopes needed for sync (read-only accounting data).
SCOPES = "ZohoBooks.fullaccess.all"

EXPIRY_MARGIN_SECONDS = 300


class ZohoAuthError(Exception):
    """Login or refresh failed. Messages never include token values."""


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    access_expires_at: float
    organization_id: str
    api_domain: str  # the data center's API base URL

    @classmethod
    def from_zoho(cls, payload: dict, now: float) -> "TokenSet":
        try:
            return cls(
                access_token=payload["access_token"],
                refresh_token=payload.get("refresh_token", ""),
                access_expires_at=now + float(payload.get("expires_in", 3600)),
                organization_id=payload.get("organization_id", ""),
                api_domain=payload.get("api_domain", "https://www.zohoapis.com"),
            )
        except KeyError as exc:
            raise ZohoAuthError(f"token response missing {exc.args[0]}") from None


def authorize_url(client_id: str, redirect_uri: str, state: str, scope: str = SCOPES,
                  accounts_url: str = AUTHORIZE_URL) -> str:
    return accounts_url + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
    })


class TokenExchanger(Protocol):
    mode: str

    def refresh(self, refresh_token: str, organization_id: str) -> TokenSet: ...

    def revoke(self, token: str) -> None: ...


def _token_error(response: httpx.Response) -> ZohoAuthError:
    try:
        detail = response.json().get("error", "")
    except ValueError:
        detail = ""
    return ZohoAuthError(f"Zoho token endpoint returned {response.status_code} {detail}".strip())


class DirectExchanger:
    """Zoho Books: the daemon holds the client secret."""

    mode = "direct"

    def __init__(self, client_id: str, client_secret: str, http: httpx.Client,
                 clock: Callable[[], float] = time.time,
                 token_url: str = TOKEN_URL) -> None:
        self._auth = (client_id, client_secret)
        self.client_id = client_id
        self.http = http
        self.clock = clock
        self.token_url = token_url

    def exchange_code(self, code: str, redirect_uri: str, organization_id: str = "") -> TokenSet:
        response = self.http.post(
            self.token_url,
            auth=self._auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "authorization_code", "code": code,
                  "redirect_uri": redirect_uri},
        )
        if response.status_code != 200:
            raise _token_error(response)
        tokens = TokenSet.from_zoho(response.json(), self.clock())
        if organization_id:
            tokens.organization_id = organization_id
        return tokens

    def refresh(self, refresh_token: str, organization_id: str) -> TokenSet:
        response = self.http.post(
            self.token_url,
            auth=self._auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        if response.status_code != 200:
            raise _token_error(response)
        tokens = TokenSet.from_zoho(response.json(), self.clock())
        tokens.organization_id = organization_id
        # Zoho may not return a new refresh token; keep the old one
        if not tokens.refresh_token:
            tokens.refresh_token = refresh_token
        return tokens

    def revoke(self, token: str) -> None:
        response = self.http.post(REVOKE_URL, auth=self._auth,
                                  headers={"Accept": "application/json"},
                                  data={"token": token})
        if response.status_code != 200:
            raise _token_error(response)


@dataclass
class Connection:
    """What is stored per Zoho Books organization. Only ``refresh_token`` is secret."""

    organization_id: str
    mode: str
    refresh_token: str
    refresh_expires_at: float
    company_name: str = ""
    api_domain: str = "https://www.zohoapis.com"


class TokenVault:
    """Keeps refresh tokens in the keychain and access tokens in memory."""

    def __init__(self, store: SecretStore, exchangers: dict[str, TokenExchanger],
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.exchangers = exchangers
        self.clock = clock
        self._access: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @staticmethod
    def _entry(org_id: str) -> str:
        return f"zoho:{org_id}:connection"

    def save(self, tokens: TokenSet, mode: str, company_name: str = "") -> Connection:
        connection = Connection(
            organization_id=tokens.organization_id,
            mode=mode,
            refresh_token=tokens.refresh_token,
            refresh_expires_at=tokens.access_expires_at + 86400 * 365,
            company_name=company_name,
            api_domain=tokens.api_domain,
        )
        self.store.set(self._entry(tokens.organization_id), json.dumps(asdict(connection)))
        self._access[tokens.organization_id] = (tokens.access_token, tokens.access_expires_at)
        return connection

    def connection(self, org_id: str) -> Connection | None:
        raw = self.store.get(self._entry(org_id))
        return Connection(**json.loads(raw)) if raw else None

    def forget(self, org_id: str) -> None:
        self.store.delete(self._entry(org_id))
        self._access.pop(org_id, None)

    def invalidate_access(self, org_id: str) -> None:
        self._access.pop(org_id, None)

    def _lock(self, org_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(org_id, threading.Lock())

    def access_token(self, org_id: str) -> str:
        with self._lock(org_id):
            cached = self._access.get(org_id)
            if cached and cached[1] - EXPIRY_MARGIN_SECONDS > self.clock():
                return cached[0]
            connection = self.connection(org_id)
            if connection is None:
                raise ZohoAuthError(f"Zoho organization {org_id} is not connected")
            exchanger = self.exchangers[connection.mode]
            tokens = exchanger.refresh(connection.refresh_token, org_id)
            self.save(tokens, connection.mode, connection.company_name)
            return tokens.access_token
