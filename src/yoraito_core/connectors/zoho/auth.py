"""Zoho Books login: OAuth 2.0 authorization code with a client secret.

Facts from Zoho's OAuth docs (zoho.com/books/api/v3/oauth, checked 10 Nov 2026):

* Server-based apps have a client id and a client secret. The daemon holds
  both and talks to Zoho directly (no PKCE).
* Zoho runs separate data centres. With "Multi DC" turned on for the client,
  the login starts at accounts.zoho.com and the redirect carries ``location``
  and ``accounts-server`` (e.g. ``https://accounts.zoho.eu``). Codes, refreshes
  and revokes must go to that domain-specific accounts server. The token
  response's ``api_domain`` is where API calls go.
* Access tokens last an hour. Refresh tokens last until revoked, but a user
  keeps at most 20 (the 21st invalidates the oldest), and a refresh token can
  mint at most 10 access tokens in 10 minutes.
* ``access_type=offline`` returns a refresh token; ``prompt=consent`` makes
  Zoho ask again and issue a fresh one on every connect.
* The token endpoint can answer 200 with ``{"error": ...}``, so the body is
  checked as well as the status.

One login reaches every Zoho Books organisation of that user, so tokens are
stored per login (``auth_id``), like Xero, and organisations point at it.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from urllib.parse import urlencode, urlsplit

import httpx

from ...secretstore import SecretStore

DEFAULT_ACCOUNTS_SERVER = "https://accounts.zoho.com"
# Zoho's accounts domains. The redirect's ``accounts-server`` is checked against
# this list before the client secret is sent there.
ACCOUNTS_SERVERS = frozenset({
    "https://accounts.zoho.com", "https://accounts.zoho.eu", "https://accounts.zoho.in",
    "https://accounts.zoho.com.au", "https://accounts.zoho.jp", "https://accounts.zoho.ca",
    "https://accounts.zohocloud.ca", "https://accounts.zoho.com.cn", "https://accounts.zoho.sa",
    "https://accounts.zoho.ae",
})
API_DOMAIN_SUFFIXES = (".zohoapis.com", ".zohoapis.eu", ".zohoapis.in", ".zohoapis.com.au", ".zohoapis.jp",
                       ".zohoapis.ca", ".zohocloud.ca", ".zohoapis.com.cn", ".zohoapis.sa", ".zohoapis.ae")
DEFAULT_API_DOMAIN = "https://www.zohoapis.com"
# Read-only: organisation settings and items, chart of accounts and journals,
# contacts, invoices, bills.
SCOPES = ",".join([
    # Everything the connector reads: documents, reports, ledger, master data and projects.
    "ZohoBooks.settings.READ", "ZohoBooks.accountants.READ", "ZohoBooks.contacts.READ",
    "ZohoBooks.invoices.READ", "ZohoBooks.bills.READ", "ZohoBooks.creditnotes.READ",
    "ZohoBooks.debitnotes.READ", "ZohoBooks.customerpayments.READ", "ZohoBooks.vendorpayments.READ",
    "ZohoBooks.banking.READ", "ZohoBooks.expenses.READ", "ZohoBooks.estimates.READ",
    "ZohoBooks.projects.READ", "ZohoBooks.purchaseorders.READ", "ZohoBooks.salesorders.READ",
    "ZohoBooks.deliverychallans.READ",
])
EXPIRY_MARGIN_SECONDS = 300


class ZohoAuthError(Exception):
    """Login or refresh failed. Messages never include token values."""


def accounts_server(value: str | None) -> str:
    """The accounts server from a redirect, checked against Zoho's domains."""
    if not value:
        return DEFAULT_ACCOUNTS_SERVER
    server = value.strip().rstrip("/")
    if server not in ACCOUNTS_SERVERS:
        raise ZohoAuthError(f"unexpected Zoho accounts server {server!r}")
    return server


def api_domain(value: str | None) -> str:
    """The API domain from a token response, checked to be a Zoho API host."""
    if not value:
        return DEFAULT_API_DOMAIN
    parts = urlsplit(value.strip())
    host = parts.hostname or ""
    if parts.scheme != "https" or not any(host.endswith(s) for s in API_DOMAIN_SUFFIXES):
        raise ZohoAuthError(f"unexpected Zoho API domain {value!r}")
    return f"https://{host}"


def authorize_url(client_id: str, redirect_uri: str, state: str, scope: str = SCOPES) -> str:
    return f"{DEFAULT_ACCOUNTS_SERVER}/oauth/v2/auth?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
    })


@dataclass
class ZohoLogin:
    """What is kept per Zoho login. Only ``refresh_token`` is secret."""

    auth_id: str
    refresh_token: str
    accounts_server: str
    api_domain: str
    client_id: str


class ZohoAuth:
    """Refresh tokens in the keychain (one per login), access tokens in memory."""

    def __init__(self, client_id: str, client_secret: str, store: SecretStore, http: httpx.Client,
                 clock: Callable[[], float] = time.time) -> None:
        self.client_id = client_id
        self._client_secret = client_secret
        self.store = store
        self.http = http
        self.clock = clock
        self._access: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @staticmethod
    def _entry(auth_id: str) -> str:
        return f"zoho:{auth_id}:login"

    def _post_token(self, server: str, data: dict) -> dict:
        response = self.http.post(f"{server}/oauth/v2/token",
                                  data={**data, "client_id": self.client_id,
                                        "client_secret": self._client_secret},
                                  headers={"Accept": "application/json"})
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or "error" in body or "access_token" not in body:
            detail = body.get("error", "") if isinstance(body, dict) else ""
            raise ZohoAuthError(f"Zoho token endpoint returned {response.status_code} {detail}".strip())
        return body

    def exchange_code(self, code: str, redirect_uri: str, server: str | None = None) -> ZohoLogin:
        """Trade the redirect's code for tokens at the user's accounts server."""
        server = accounts_server(server)
        body = self._post_token(server, {"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": redirect_uri})
        if not body.get("refresh_token"):
            raise ZohoAuthError("Zoho returned no refresh token; access_type=offline is needed")
        login = ZohoLogin(auth_id=secrets.token_hex(8), refresh_token=body["refresh_token"],
                          accounts_server=server, api_domain=api_domain(body.get("api_domain")),
                          client_id=self.client_id)
        self.store.set(self._entry(login.auth_id), json.dumps(asdict(login)))
        self._access[login.auth_id] = (body["access_token"], self.clock() + float(body.get("expires_in", 3600)))
        return login

    def login(self, auth_id: str) -> ZohoLogin | None:
        raw = self.store.get(self._entry(auth_id))
        return ZohoLogin(**json.loads(raw)) if raw else None

    def invalidate_access(self, auth_id: str) -> None:
        self._access.pop(auth_id, None)

    def _lock(self, auth_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(auth_id, threading.Lock())

    def access_token(self, auth_id: str) -> str:
        with self._lock(auth_id):
            cached = self._access.get(auth_id)
            if cached and cached[1] - EXPIRY_MARGIN_SECONDS > self.clock():
                return cached[0]
            login = self.login(auth_id)
            if login is None:
                raise ZohoAuthError("this Zoho login is not connected")
            body = self._post_token(login.accounts_server, {"grant_type": "refresh_token",
                                                            "refresh_token": login.refresh_token})
            # Zoho keeps the refresh token; a response may still carry a new one.
            if body.get("refresh_token") and body["refresh_token"] != login.refresh_token:
                login.refresh_token = body["refresh_token"]
                self.store.set(self._entry(auth_id), json.dumps(asdict(login)))
            self._access[auth_id] = (body["access_token"], self.clock() + float(body.get("expires_in", 3600)))
            return body["access_token"]

    def revoke(self, auth_id: str) -> None:
        login = self.login(auth_id)
        if login is None:
            return
        self.http.post(f"{login.accounts_server}/oauth/v2/token/revoke", data={"token": login.refresh_token},
                       headers={"Accept": "application/json"})
        self.store.delete(self._entry(auth_id))
        self._access.pop(auth_id, None)
