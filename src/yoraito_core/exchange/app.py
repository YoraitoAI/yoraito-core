"""Hosted token exchange for Yoraito's own Intuit app.

Stateless. It holds one secret, Yoraito's Intuit client secret, and does three
things with it:

``GET /qbo/callback``
    Intuit redirects here after the user approves. The service swaps the code
    for tokens, seals them to the public key in ``state``
    (:mod:`yoraito_core.oauth.sealed`) and redirects the browser to the
    user's daemon at ``http://127.0.0.1:<port>/oauth/qbo/hosted``.
``POST /qbo/refresh``
    The daemon sends a refresh token; the service adds the client secret and
    forwards it to Intuit.
``POST /qbo/revoke``
    Same, for disconnecting.

It stores nothing and never calls the QuickBooks data API, so ledger data
never reaches it. Tokens do pass through it in memory. Run it with access logs
off (``uvicorn --no-access-log``) so callback query strings are not written.

Configuration (environment): ``INTUIT_CLIENT_ID``, ``INTUIT_CLIENT_SECRET``,
``EXCHANGE_PUBLIC_URL`` (for example ``https://auth.yoraito.ai``).
"""

from __future__ import annotations

import os
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ..connectors.quickbooks.auth import REVOKE_URL, TOKEN_URL
from ..oauth.sealed import seal
from ..oauth.state import parse_state

_PASS_THROUGH = ("token_type", "access_token", "refresh_token", "expires_in", "x_refresh_token_expires_in")
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def create_app(
    client_id: str | None = None,
    client_secret: str | None = None,
    public_url: str | None = None,
    http: httpx.Client | None = None,
    token_url: str = TOKEN_URL,
) -> Starlette:
    client_id = client_id or os.environ["INTUIT_CLIENT_ID"]
    client_secret = client_secret or os.environ["INTUIT_CLIENT_SECRET"]
    public_url = (public_url or os.environ["EXCHANGE_PUBLIC_URL"]).rstrip("/")
    redirect_uri = f"{public_url}/qbo/callback"
    http = http or httpx.Client(timeout=30.0)
    auth = (client_id, client_secret)

    def back_to_daemon(port: int, params: dict) -> Response:
        return RedirectResponse(
            f"http://127.0.0.1:{port}/oauth/qbo/hosted?{urlencode(params)}", status_code=302, headers=_NO_STORE
        )

    async def callback(request: Request) -> Response:
        q = request.query_params
        try:
            parsed = parse_state(q.get("state", ""))
        except ValueError:
            return JSONResponse({"error": "bad_state"}, status_code=400, headers=_NO_STORE)
        if not parsed.public_key:
            return JSONResponse({"error": "state_missing_key"}, status_code=400, headers=_NO_STORE)
        state = q["state"]
        if q.get("error"):
            return back_to_daemon(parsed.port, {"state": state, "error": q["error"][:64]})
        code, realm_id = q.get("code", ""), q.get("realmId", "")
        if not code or not realm_id.isdigit():
            return back_to_daemon(parsed.port, {"state": state, "error": "missing_code"})
        response = await run_in_threadpool(
            http.post,
            token_url,
            auth=auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
        )
        if response.status_code != 200:
            return back_to_daemon(parsed.port, {"state": state, "error": f"intuit_{response.status_code}"})
        tokens = {k: v for k, v in response.json().items() if k in _PASS_THROUGH}
        tokens["realmId"] = realm_id
        sealed = seal(tokens, parsed.public_key, aad=parsed.nonce)
        return back_to_daemon(parsed.port, {"state": state, "sealed": sealed})

    async def refresh(request: Request) -> Response:
        body = await _json(request)
        token = body.get("refresh_token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not 10 <= len(token) <= 512:
            return JSONResponse({"error": "bad_request"}, status_code=400, headers=_NO_STORE)
        response = await run_in_threadpool(
            http.post,
            token_url,
            auth=auth,
            headers={"Accept": "application/json"},
            data={"grant_type": "refresh_token", "refresh_token": token},
        )
        if response.status_code != 200:
            return JSONResponse({"error": f"intuit_{response.status_code}"}, status_code=response.status_code,
                                headers=_NO_STORE)
        return JSONResponse({k: v for k, v in response.json().items() if k in _PASS_THROUGH}, headers=_NO_STORE)

    async def revoke(request: Request) -> Response:
        body = await _json(request)
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not 10 <= len(token) <= 4096:
            return JSONResponse({"error": "bad_request"}, status_code=400, headers=_NO_STORE)
        response = await run_in_threadpool(http.post, REVOKE_URL, auth=auth, headers={"Accept": "application/json"}, json={"token": token})
        return JSONResponse({"revoked": response.status_code == 200}, status_code=200 if response.status_code == 200 else 502,
                            headers=_NO_STORE)

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/qbo/callback", callback, methods=["GET"]),
            Route("/qbo/refresh", refresh, methods=["POST"]),
            Route("/qbo/revoke", revoke, methods=["POST"]),
            Route("/health", health, methods=["GET"]),
        ]
    )


async def _json(request: Request):
    try:
        return await request.json()
    except ValueError:
        return None
