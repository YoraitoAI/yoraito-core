"""Xero login: OAuth 2.0 authorization code with PKCE.

Facts from Xero's developer docs (checked 9 Nov 2026):

* Desktop apps use the "Auth Code with PKCE" grant: the app has a client id
  and **no client secret**, so the daemon talks to Xero directly and needs no
  hosted token exchange (unlike QuickBooks).
* Redirect URIs must be https except ``localhost``, so the daemon's own
  ``http://localhost:<port>/oauth/xero/callback`` works in production.
* Access tokens last 30 minutes, refresh tokens 60 days. Every refresh returns
  a new refresh token that must be saved; the old one keeps working for a
  30-minute grace period only.
* One login can reach several organisations ("tenants"); ``GET /connections``
  lists them, and every API call names one in the ``xero-tenant-id`` header.

Because one refresh token serves every organisation the user connected in
that login, tokens are stored per login (``auth_id``), not per organisation:
two organisations sharing a copy would rotate it out from under each other.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from urllib.parse import urlencode

import httpx

from ...secretstore import SecretStore

AUTHORIZE_URL = "https://login.xero.com/identity/connect/authorize"
TOKEN_URL = "https://identity.xero.com/connect/token"  # nosec B105 - a public OAuth token endpoint URL, not a secret
REVOKE_URL = "https://identity.xero.com/connect/revocation"
CONNECTIONS_URL = "https://api.xero.com/connections"
SCOPES = (
    "openid profile email offline_access accounting.settings.read accounting.transactions.read "
    "accounting.contacts.read accounting.reports.read accounting.journals.read accounting.budgets.read"
)
EXPIRY_MARGIN_SECONDS = 120


class XeroAuthError(Exception):
    """Login or refresh failed. Messages never include token values."""


def authorize_url(client_id: str, redirect_uri: str, state: str, code_challenge: str, scopes: str = SCOPES) -> str:
    return AUTHORIZE_URL + "?" + urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })


def jwt_claims(token: str) -> dict:
    """The claims of a JWT access token, unverified: used only to name the login."""
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


@dataclass
class XeroLogin:
    """What is kept per Xero login. Only ``refresh_token`` is secret."""

    auth_id: str
    refresh_token: str
    refresh_expires_at: float
    client_id: str
    # The ``authentication_event_id`` claim of the login that saved this entry: the
    # organisations ticked in that one login share it (see ``connections``).
    auth_event_id: str = ""


class XeroAuth:
    """Refresh tokens in the keychain (one per login), access tokens in memory."""

    def __init__(self, client_id: str, store: SecretStore, http: httpx.Client,
                 clock: Callable[[], float] = time.time) -> None:
        self.client_id = client_id
        self.store = store
        self.http = http
        self.clock = clock
        self._access: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @staticmethod
    def _entry(auth_id: str) -> str:
        return f"xero:{auth_id}:login"

    def _post_token(self, data: dict) -> dict:
        response = self.http.post(TOKEN_URL, data={**data, "client_id": self.client_id},
                                  headers={"Accept": "application/json"})
        if response.status_code != 200:
            try:
                detail = response.json().get("error", "")
            except ValueError:
                detail = ""
            raise XeroAuthError(f"Xero token endpoint returned {response.status_code} {detail}".strip())
        return response.json()

    def _save(self, auth_id: str, body: dict, auth_event_id: str = "") -> XeroLogin:
        now = self.clock()
        login = XeroLogin(auth_id=auth_id, refresh_token=body["refresh_token"],
                          refresh_expires_at=now + 60 * 24 * 3600, client_id=self.client_id,
                          auth_event_id=auth_event_id)
        self.store.set(self._entry(auth_id), json.dumps(asdict(login)))
        self._access[auth_id] = (body["access_token"], now + float(body.get("expires_in", 1800)))
        return login

    def exchange_code(self, code: str, verifier: str, redirect_uri: str) -> XeroLogin:
        body = self._post_token({"grant_type": "authorization_code", "code": code,
                                 "redirect_uri": redirect_uri, "code_verifier": verifier})
        if "refresh_token" not in body:
            raise XeroAuthError("Xero returned no refresh token; the offline_access scope is needed")
        claims = jwt_claims(body["access_token"])
        auth_id = claims.get("xero_userid") or claims.get("sub") or claims.get("authentication_event_id")
        if not auth_id:
            raise XeroAuthError("could not tell which Xero user signed in")
        return self._save(str(auth_id), body, str(claims.get("authentication_event_id") or ""))

    def login(self, auth_id: str) -> XeroLogin | None:
        raw = self.store.get(self._entry(auth_id))
        return XeroLogin(**json.loads(raw)) if raw else None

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
                raise XeroAuthError("this Xero login is not connected")
            if login.refresh_expires_at <= self.clock():
                raise XeroAuthError("the Xero login expired after 60 days; connect again")
            body = self._post_token({"grant_type": "refresh_token", "refresh_token": login.refresh_token})
            # Xero rotates the refresh token on every use: store the new one first.
            self._save(auth_id, body, login.auth_event_id)
            return body["access_token"]

    def connections(self, auth_id: str, auth_event_id: str | None = None) -> list[dict]:
        """Organisations this login may read (tenantType ORGANISATION only).

        Without ``auth_event_id`` this is every organisation the Xero user has ever
        connected to the app. With the ``authentication_event_id`` of a login
        (``XeroLogin.auth_event_id`` right after ``exchange_code``), Xero returns only
        the organisations ticked in that login: ``GET /connections?authEventId=``,
        a filter in Xero's Identity API definition (xero-identity.yaml, checked
        11 Nov 2026).
        """
        params = {"authEventId": auth_event_id} if auth_event_id else None
        response = self.http.get(CONNECTIONS_URL, params=params,
                                 headers={"Authorization": f"Bearer {self.access_token(auth_id)}",
                                          "Accept": "application/json"})
        if response.status_code != 200:
            raise XeroAuthError(f"Xero connections returned {response.status_code}")
        return [c for c in response.json() if c.get("tenantType") == "ORGANISATION"]

    def revoke(self, auth_id: str) -> None:
        login = self.login(auth_id)
        if login is None:
            return
        basic = base64.b64encode(f"{self.client_id}:".encode()).decode()
        self.http.post(REVOKE_URL, data={"token": login.refresh_token},
                       headers={"Authorization": f"Basic {basic}"})
        self.store.delete(self._entry(auth_id))
        self._access.pop(auth_id, None)
