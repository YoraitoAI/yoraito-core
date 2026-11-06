import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from yoraito_core import installkey
from yoraito_core.localapi import LocalGuard

PORT = 8765
KEY = "test-install-key"


def make_client() -> TestClient:
    async def data(request):
        return JSONResponse({"rows": [1, 2, 3]})

    async def health(request):
        return JSONResponse({"ok": True})

    app = Starlette(routes=[
        Route("/api/v1/data", data),
        Route("/api/health", health),
        Route("/oauth/qbo/callback", health),
    ])
    guarded = LocalGuard(app, port=PORT, install_key=lambda: KEY)
    return TestClient(guarded, base_url=f"http://127.0.0.1:{PORT}")


def test_key_required():
    client = make_client()
    assert client.get("/api/v1/data").status_code == 401
    assert client.get("/api/v1/data", headers={"X-Yoraito-Key": "wrong"}).status_code == 401
    ok = client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY})
    assert ok.status_code == 200
    assert ok.json() == {"rows": [1, 2, 3]}


def test_rebound_host_is_refused_even_with_key():
    client = make_client()
    r = client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY, "Host": "evil.example:8765"})
    assert r.status_code == 403
    assert r.json() == {"error": "host_not_allowed"}


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "[::1]:8765"])
def test_loopback_names_allowed(host):
    client = make_client()
    assert client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY, "Host": host}).status_code == 200


def test_wrong_port_in_host_refused():
    client = make_client()
    assert client.get("/api/health", headers={"Host": "127.0.0.1:9999"}).status_code == 403


def test_cross_origin_refused():
    client = make_client()
    r = client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY, "Origin": "https://evil.example"})
    assert r.status_code == 403
    same = client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY, "Origin": f"http://127.0.0.1:{PORT}"})
    assert same.status_code == 200


def test_open_paths_skip_key_but_not_host():
    client = make_client()
    assert client.get("/api/health").status_code == 200
    assert client.get("/oauth/qbo/callback").status_code == 200
    assert client.get("/oauth/qbo/callback", headers={"Host": "evil.example"}).status_code == 403


def test_browser_session_cookie():
    client = make_client()
    token = installkey.browser_session_token(KEY)
    assert token != KEY
    r = client.get("/api/v1/data", headers={"Cookie": f"other=1; yoraito_session={token}"})
    assert r.status_code == 200
    assert client.get("/api/v1/data", headers={"Cookie": "yoraito_session=forged"}).status_code == 401


def test_no_cors_and_security_headers():
    client = make_client()
    r = client.get("/api/v1/data", headers={"X-Yoraito-Key": KEY})
    assert "access-control-allow-origin" not in r.headers
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cache-control"] == "no-store"
    denied = client.get("/api/v1/data")
    assert denied.headers["x-frame-options"] == "DENY"


def test_install_key_persists_and_rotates():
    from yoraito_core.secretstore import MemorySecretStore

    store = MemorySecretStore()
    first = installkey.load_or_create(store, "sync")
    assert installkey.load_or_create(store, "sync") == first
    second = installkey.rotate(store, "sync")
    assert second != first
    assert installkey.load_or_create(store, "sync") == second
