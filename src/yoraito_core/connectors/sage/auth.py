"""Sage Accounting login: OAuth 2.0 authorization code with a client secret.

Facts from Sage's authentication guide
(https://developer.sage.com/accounting/guides/authenticating/authentication/, checked 11 Nov 2026).
developer.sage.com answers automated clients with a Cloudflare challenge, so
the guide was read from the Wayback Machine copy of 31 Jan 2026
(web.archive.org/web/20260131110732/...):

* The browser goes to ``https://www.sageone.com/oauth2/auth/central`` with
  ``filter=apiv3.1`` (only countries on API v3.1), ``client_id``,
  ``response_type=code``, ``redirect_uri``, ``scope`` (``readonly`` or
  ``full_access``), ``state``, and optionally ``country``, ``locale`` and PKCE
  (``code_challenge``, ``code_challenge_method=S256``). The redirect carries
  ``code``, ``country`` and ``state``. Without ``country`` the user picks one
  and is routed to Sage's UK, EU or North American authorization server.
* The code is single use and expires after 60 seconds. It is swapped at
  ``POST https://oauth.accounting.sage.com/token`` (form-encoded, ``Accept:
  application/json``) with ``client_id`` **and** ``client_secret`` in the
  body. PKCE is extra protection, not a replacement: the guide lists the
  secret as required for both the code swap and refreshes, and documents no
  public-client option. So a desktop app either holds a secret or asks a
  server that does.
* Access tokens last 5 minutes (``expires_in`` 300). Refresh tokens last 31
  days (``refresh_token_expires_in`` 2678400) and every refresh returns a new
  one. The guide does not say whether the previous refresh token keeps
  working, so the new one is stored before the access token is used, as for
  Xero. A login unused for 31 days has to connect again.
* ``requested_by_id`` in the token response is the id of the user who
  authorised; it names the login here.
* ``POST https://oauth.accounting.sage.com/revoke`` with client id, secret and
  ``token`` revokes a refresh token. Access tokens cannot be revoked.
* Errors come back as HTTP 400 with ``error`` (``invalid_grant``: code expired
  or used, refresh token expired or revoked; ``invalid_client``: wrong id or
  secret) and ``error_description``.
* One access token reaches every business the user can see (``GET
  /businesses``); each API call names one in the ``X-Business`` header. See
  :mod:`.client`.

Because businesses of one login share one rotating refresh token, tokens are
stored per login (``auth_id``), not per business, as for Xero.

**Bring-your-own app** (this module). The user registers an app in Sage's
developer portal. Its client id and secret go into the OS keychain with
:func:`save_app` and never into a settings file; :meth:`SageAuth.bring_your_own`
reads them back and the daemon calls Sage's token endpoint itself
(:class:`DirectExchanger`). The guide does not say whether Sage accepts an
``http://localhost`` redirect URI; if it does not, the user needs an https
relay page, as for QuickBooks.

**Hosted exchange** (later, not built). Every token call goes through an
``exchanger`` (:class:`TokenExchanger`: ``token(form)`` and ``revoke(token)``).
A ``HostedExchanger`` would post the same form, without a secret, to Yoraito's
exchange (``/sage/token``, ``/sage/revoke``), which adds Yoraito's Sage client
secret and forwards it to ``oauth.accounting.sage.com``, as
:mod:`yoraito_core.exchange` does for Intuit. Its login would redirect to
``<exchange>/sage/callback``, which swaps the code and seals the token
response (including ``requested_by_id``) to the daemon with
:mod:`yoraito_core.oauth.sealed`; the daemon stores what it unseals with
:meth:`SageAuth.save_tokens`. Nothing else here changes.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Protocol
from urllib.parse import urlencode

import httpx

from ...secretstore import SecretStore

AUTHORIZE_URL = "https://www.sageone.com/oauth2/auth/central"
TOKEN_URL = "https://oauth.accounting.sage.com/token"  # nosec B105 - a public OAuth token endpoint URL, not a secret
REVOKE_URL = "https://oauth.accounting.sage.com/revoke"
SCOPE_READONLY = "readonly"
ACCESS_SECONDS = 300
REFRESH_SECONDS = 31 * 24 * 3600
# Access tokens last five minutes; refresh a minute early.
EXPIRY_MARGIN_SECONDS = 60
APP_ENTRY = "sage:app"


class SageAuthError(Exception):
    """Login or refresh failed. Messages never include token or secret values."""

    def __init__(self, message: str, error: str = "") -> None:
        super().__init__(message)
        self.error = error


def authorize_url(client_id: str, redirect_uri: str, state: str, scope: str = SCOPE_READONLY,
                  code_challenge: str | None = None, country: str | None = None,
                  locale: str | None = None) -> str:
    """Where to send the browser. ``country`` (e.g. ``gb``) skips Sage's country picker."""
    params = {"filter": "apiv3.1", "response_type": "code", "client_id": client_id,
              "redirect_uri": redirect_uri, "scope": scope, "state": state}
    if code_challenge:
        params.update(code_challenge=code_challenge, code_challenge_method="S256")
    if country:
        params["country"] = country.strip().lower()
    if locale:
        params["locale"] = locale
    return AUTHORIZE_URL + "?" + urlencode(params)


def save_app(store: SecretStore, client_id: str, client_secret: str) -> None:
    """Keep a bring-your-own Sage app's id and secret in the keychain."""
    if not client_id or not client_secret:
        raise ValueError("client id and client secret are both required")
    store.set(APP_ENTRY, json.dumps({"client_id": client_id, "client_secret": client_secret}))


def load_app(store: SecretStore) -> tuple[str, str] | None:
    raw = store.get(APP_ENTRY)
    if not raw:
        return None
    app = json.loads(raw)
    return app["client_id"], app["client_secret"]


def _token_body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if response.status_code != 200 or "error" in body or "access_token" not in body:
        error = str(body.get("error") or "")
        detail = str(body.get("error_description") or "")[:200]
        message = f"Sage token endpoint returned {response.status_code} {error}".strip()
        raise SageAuthError(f"{message}: {detail}" if detail else message, error)
    return body


def jwt_claims(token: str) -> dict:
    """The claims of a JWT, unverified: only a fallback name for the login."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


class TokenExchanger(Protocol):
    mode: str
    client_id: str

    def token(self, form: dict) -> dict:
        """POST ``form`` to the token endpoint; the token response, or :class:`SageAuthError`."""
        ...

    def revoke(self, token: str) -> None: ...


class DirectExchanger:
    """Bring-your-own Sage app: the daemon holds the client secret and calls Sage."""

    mode = "byo"

    def __init__(self, client_id: str, client_secret: str, http: httpx.Client) -> None:
        self.client_id = client_id
        self._client_secret = client_secret
        self.http = http

    def token(self, form: dict) -> dict:
        response = self.http.post(TOKEN_URL, data={**form, "client_id": self.client_id,
                                                   "client_secret": self._client_secret},
                                  headers={"Accept": "application/json"})
        return _token_body(response)

    def revoke(self, token: str) -> None:
        self.http.post(REVOKE_URL, data={"client_id": self.client_id, "client_secret": self._client_secret,
                                         "token": token}, headers={"Accept": "application/json"})


@dataclass
class SageLogin:
    """What is kept per Sage login. Only ``refresh_token`` is secret."""

    auth_id: str
    refresh_token: str
    refresh_expires_at: float
    client_id: str
    mode: str
    country: str = ""


class SageAuth:
    """Refresh tokens in the keychain (one per login), access tokens in memory."""

    def __init__(self, exchanger: TokenExchanger, store: SecretStore, http: httpx.Client,
                 clock: Callable[[], float] = time.time) -> None:
        self.exchanger = exchanger
        self.store = store
        self.http = http
        self.clock = clock
        self._access: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @classmethod
    def bring_your_own(cls, store: SecretStore, http: httpx.Client,
                       clock: Callable[[], float] = time.time) -> SageAuth:
        """Login with the user's own Sage app, whose id and secret are in the keychain."""
        app = load_app(store)
        if app is None:
            raise SageAuthError("no Sage app in the keychain; save its client id and secret first")
        return cls(DirectExchanger(app[0], app[1], http), store, http, clock)

    @property
    def client_id(self) -> str:
        return self.exchanger.client_id

    @staticmethod
    def _entry(auth_id: str) -> str:
        return f"sage:{auth_id}:login"

    def save_tokens(self, body: dict, country: str = "", auth_id: str | None = None) -> SageLogin:
        """Store a token response: the refresh token in the keychain, the access token in memory."""
        if not body.get("refresh_token"):
            raise SageAuthError("Sage returned no refresh token")
        if auth_id is None:
            claims = jwt_claims(body["access_token"])
            auth_id = body.get("requested_by_id") or claims.get("sub")
            if not auth_id:
                raise SageAuthError("could not tell which Sage user signed in")
        now = self.clock()
        lifetime = body.get("refresh_token_expires_in")
        login = SageLogin(auth_id=str(auth_id), refresh_token=body["refresh_token"],
                          refresh_expires_at=now + float(REFRESH_SECONDS if lifetime is None else lifetime),
                          client_id=self.client_id, mode=self.exchanger.mode,
                          country=(country or "").strip().lower())
        self.store.set(self._entry(login.auth_id), json.dumps(asdict(login)))
        self._access[login.auth_id] = (body["access_token"], now + float(body.get("expires_in") or ACCESS_SECONDS))
        return login

    def exchange_code(self, code: str, redirect_uri: str, verifier: str | None = None,
                      country: str | None = None) -> SageLogin:
        """Swap the redirect's ``code`` (within 60 seconds) for tokens."""
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri}
        if verifier:
            form["code_verifier"] = verifier
        return self.save_tokens(self.exchanger.token(form), country or "")

    def login(self, auth_id: str) -> SageLogin | None:
        raw = self.store.get(self._entry(auth_id))
        return SageLogin(**json.loads(raw)) if raw else None

    def invalidate_access(self, auth_id: str) -> None:
        self._access.pop(auth_id, None)

    def _lock(self, auth_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(auth_id, threading.Lock())

    def _refresh(self, login: SageLogin) -> dict:
        return self.exchanger.token({"grant_type": "refresh_token", "refresh_token": login.refresh_token})

    def access_token(self, auth_id: str) -> str:
        with self._lock(auth_id):
            cached = self._access.get(auth_id)
            if cached and cached[1] - EXPIRY_MARGIN_SECONDS > self.clock():
                return cached[0]
            login = self.login(auth_id)
            if login is None:
                raise SageAuthError("this Sage login is not connected")
            if login.refresh_expires_at <= self.clock():
                raise SageAuthError("the Sage login was not used for 31 days and expired; connect again")
            try:
                body = self._refresh(login)
            except SageAuthError as exc:
                # Another process may have rotated the refresh token since we read it.
                latest = self.login(auth_id)
                if exc.error != "invalid_grant" or latest is None or latest.refresh_token == login.refresh_token:
                    raise
                login, body = latest, self._refresh(latest)
            if not body.get("refresh_token"):
                body = {**body, "refresh_token": login.refresh_token,
                        "refresh_token_expires_in": max(login.refresh_expires_at - self.clock(), 0)}
            # Sage hands out a new refresh token on every refresh: store it before anything else.
            self.save_tokens(body, login.country, auth_id=auth_id)
            return body["access_token"]

    def revoke(self, auth_id: str) -> None:
        login = self.login(auth_id)
        if login is None:
            return
        self.exchanger.revoke(login.refresh_token)
        self.store.delete(self._entry(auth_id))
        self._access.pop(auth_id, None)
