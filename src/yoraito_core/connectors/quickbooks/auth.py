"""QuickBooks Online login, in two modes.

Intuit facts this is built on (developer.intuit.com, checked 6 Nov 2026):

* Production redirect URIs must start with ``https`` and cannot be IP
  addresses. ``localhost`` over plain http is allowed for sandbox only.
* The token endpoint needs the app's client secret (HTTP Basic). Intuit
  documents no PKCE or public-client option, so a desktop app either holds a
  secret or asks a server that does.
* Access tokens last 60 minutes. Refresh tokens roll for 100 days and can
  change on every refresh, so the latest one must always be stored. There is
  also a five-year hard limit.

**Hosted mode** (default). Yoraito's Intuit app. The redirect URI is the
hosted exchange (``yoraito_core.exchange``), which holds Yoraito's client
secret, swaps the code for tokens and seals them to the daemon. Refreshes go
through the same service. It never sees ledger data, but tokens do pass
through it.

**Bring-your-own app.** The user's own Intuit app; its client id and secret
stay in their keychain and the daemon talks to Intuit directly. Production
needs an https redirect, so the user registers a static relay page that only
forwards ``code``/``state``/``realmId`` to 127.0.0.1. Sandbox can register
``http://localhost:<port>/oauth/qbo/callback`` and skip the relay.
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

AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"  # nosec B105 - a public OAuth token endpoint URL, not a secret
REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
SCOPE_ACCOUNTING = "com.intuit.quickbooks.accounting"

# Refresh this long before the access token's stated expiry.
EXPIRY_MARGIN_SECONDS = 300


class QboAuthError(Exception):
    """Login or refresh failed. Messages never include token values."""


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    access_expires_at: float
    refresh_expires_at: float
    realm_id: str

    @classmethod
    def from_intuit(cls, payload: dict, realm_id: str, now: float) -> TokenSet:
        try:
            return cls(
                access_token=payload["access_token"],
                refresh_token=payload["refresh_token"],
                access_expires_at=now + float(payload.get("expires_in", 3600)),
                refresh_expires_at=now + float(payload.get("x_refresh_token_expires_in", 8_640_000)),
                realm_id=realm_id,
            )
        except KeyError as exc:
            raise QboAuthError(f"token response missing {exc.args[0]}") from None


def authorize_url(client_id: str, redirect_uri: str, state: str, scope: str = SCOPE_ACCOUNTING) -> str:
    return AUTHORIZE_URL + "?" + urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "scope": scope,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )


class TokenExchanger(Protocol):
    mode: str

    def refresh(self, refresh_token: str, realm_id: str) -> TokenSet: ...

    def revoke(self, token: str) -> None: ...


def _token_error(response: httpx.Response) -> QboAuthError:
    try:
        detail = response.json().get("error", "")
    except ValueError:
        detail = ""
    tid = response.headers.get("intuit_tid", "")
    return QboAuthError(f"Intuit token endpoint returned {response.status_code} {detail} intuit_tid={tid}".strip())


class DirectExchanger:
    """Bring-your-own Intuit app: the daemon holds the client secret."""

    mode = "byo"

    def __init__(self, client_id: str, client_secret: str, http: httpx.Client,
                 clock: Callable[[], float] = time.time, token_url: str = TOKEN_URL) -> None:
        self._auth = (client_id, client_secret)
        self.client_id = client_id
        self.http = http
        self.clock = clock
        self.token_url = token_url

    def exchange_code(self, code: str, redirect_uri: str, realm_id: str) -> TokenSet:
        response = self.http.post(
            self.token_url,
            auth=self._auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
        )
        if response.status_code != 200:
            raise _token_error(response)
        return TokenSet.from_intuit(response.json(), realm_id, self.clock())

    def refresh(self, refresh_token: str, realm_id: str) -> TokenSet:
        response = self.http.post(
            self.token_url,
            auth=self._auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        if response.status_code != 200:
            raise _token_error(response)
        return TokenSet.from_intuit(response.json(), realm_id, self.clock())

    def revoke(self, token: str) -> None:
        response = self.http.post(REVOKE_URL, auth=self._auth, headers={"Accept": "application/json"},
                                  json={"token": token})
        if response.status_code != 200:
            raise _token_error(response)


class HostedExchanger:
    """Yoraito's Intuit app: refresh and revoke go through the hosted exchange."""

    mode = "hosted"

    def __init__(self, base_url: str, client_id: str, http: httpx.Client,
                 clock: Callable[[], float] = time.time) -> None:
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
            raise ValueError("hosted exchange must be https")
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.http = http
        self.clock = clock

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url}/qbo/callback"

    def refresh(self, refresh_token: str, realm_id: str) -> TokenSet:
        response = self.http.post(f"{self.base_url}/qbo/refresh", json={"refresh_token": refresh_token})
        if response.status_code != 200:
            raise _token_error(response)
        return TokenSet.from_intuit(response.json(), realm_id, self.clock())

    def revoke(self, token: str) -> None:
        response = self.http.post(f"{self.base_url}/qbo/revoke", json={"token": token})
        if response.status_code != 200:
            raise _token_error(response)


@dataclass
class Connection:
    """What is stored per QuickBooks company. Only ``refresh_token`` is secret."""

    realm_id: str
    environment: str  # "production" or "sandbox"
    mode: str  # "hosted" or "byo"
    refresh_token: str
    refresh_expires_at: float
    company_name: str = ""


class TokenVault:
    """Keeps refresh tokens in the keychain and access tokens in memory.

    Access tokens are never written to disk: they last an hour, and at up to
    4,096 characters they do not fit one Windows Credential Manager entry.
    """

    def __init__(self, store: SecretStore, exchangers: dict[str, TokenExchanger],
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.exchangers = exchangers
        self.clock = clock
        self._access: dict[str, tuple[str, float]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    @staticmethod
    def _entry(realm_id: str) -> str:
        return f"qbo:{realm_id}:connection"

    def save(self, tokens: TokenSet, environment: str, mode: str, company_name: str = "") -> Connection:
        connection = Connection(
            realm_id=tokens.realm_id,
            environment=environment,
            mode=mode,
            refresh_token=tokens.refresh_token,
            refresh_expires_at=tokens.refresh_expires_at,
            company_name=company_name,
        )
        self.store.set(self._entry(tokens.realm_id), json.dumps(asdict(connection)))
        self._access[tokens.realm_id] = (tokens.access_token, tokens.access_expires_at)
        return connection

    def connection(self, realm_id: str) -> Connection | None:
        raw = self.store.get(self._entry(realm_id))
        return Connection(**json.loads(raw)) if raw else None

    def forget(self, realm_id: str) -> None:
        self.store.delete(self._entry(realm_id))
        self._access.pop(realm_id, None)

    def invalidate_access(self, realm_id: str) -> None:
        self._access.pop(realm_id, None)

    def _lock(self, realm_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(realm_id, threading.Lock())

    def access_token(self, realm_id: str) -> str:
        with self._lock(realm_id):
            cached = self._access.get(realm_id)
            if cached and cached[1] - EXPIRY_MARGIN_SECONDS > self.clock():
                return cached[0]
            connection = self.connection(realm_id)
            if connection is None:
                raise QboAuthError(f"QuickBooks company {realm_id} is not connected")
            if connection.refresh_expires_at <= self.clock():
                raise QboAuthError(f"QuickBooks login for {realm_id} expired; connect again")
            exchanger = self.exchangers[connection.mode]
            tokens = exchanger.refresh(connection.refresh_token, realm_id)
            # Intuit may rotate the refresh token: store the new one before using the access token.
            self.save(tokens, connection.environment, connection.mode, connection.company_name)
            return tokens.access_token
