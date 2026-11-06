from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from starlette.testclient import TestClient

from yoraito_core.exchange.app import create_app
from yoraito_core.oauth.sealed import new_keypair, open_sealed
from yoraito_core.oauth.state import make_state


class FakeTokenEndpoint:
    def __init__(self, status=200):
        self.status = status
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "invalid_grant"})
        return httpx.Response(200, json={
            "token_type": "bearer", "access_token": "acc", "refresh_token": "ref",
            "expires_in": 3600, "x_refresh_token_expires_in": 8640000, "id_token": "not-passed-on",
        })


@pytest.fixture
def endpoint():
    return FakeTokenEndpoint()


@pytest.fixture
def client(endpoint):
    app = create_app("yoraito-client", "yoraito-secret", "https://auth.example",
                     http=httpx.Client(transport=httpx.MockTransport(endpoint)))
    return TestClient(app, base_url="https://auth.example", follow_redirects=False)


def test_callback_seals_tokens_to_daemon(client, endpoint):
    private, public = new_keypair()
    state = make_state("nonce1", 8765, public)
    r = client.get("/qbo/callback", params={"code": "c0de", "state": state, "realmId": "123"})
    assert r.status_code == 302
    location = urlparse(r.headers["location"])
    assert (location.scheme, location.netloc, location.path) == ("http", "127.0.0.1:8765", "/oauth/qbo/hosted")
    q = parse_qs(location.query)
    assert q["state"] == [state]
    assert "acc" not in r.headers["location"].split("sealed=")[0]
    tokens = open_sealed(q["sealed"][0], private, aad="nonce1")
    assert tokens["access_token"] == "acc" and tokens["realmId"] == "123"
    assert "id_token" not in tokens
    form = parse_qs(endpoint.calls[0].content.decode())
    assert form["redirect_uri"] == ["https://auth.example/qbo/callback"]
    assert r.headers["cache-control"] == "no-store"


def test_callback_passes_user_denial_back(client, endpoint):
    _, public = new_keypair()
    r = client.get("/qbo/callback", params={"error": "access_denied", "state": make_state("n", 8765, public)})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["access_denied"]
    assert endpoint.calls == []


def test_callback_rejects_state_without_key_or_bad_port(client):
    assert client.get("/qbo/callback", params={"code": "c", "state": "v1.n.8765", "realmId": "1"}).status_code == 400
    assert client.get("/qbo/callback", params={"code": "c", "state": "v1.n.80.k", "realmId": "1"}).status_code == 400


def test_callback_reports_intuit_failure_without_detail():
    endpoint = FakeTokenEndpoint(status=400)
    app = create_app("id", "secret", "https://auth.example", http=httpx.Client(transport=httpx.MockTransport(endpoint)))
    _, public = new_keypair()
    r = TestClient(app, follow_redirects=False).get(
        "/qbo/callback", params={"code": "c", "state": make_state("n", 8765, public), "realmId": "1"})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["intuit_400"]


def test_refresh_adds_secret_and_filters_fields(client, endpoint):
    r = client.post("/qbo/refresh", json={"refresh_token": "ref-1234567890"})
    assert r.status_code == 200
    assert set(r.json()) == {"token_type", "access_token", "refresh_token", "expires_in", "x_refresh_token_expires_in"}
    assert endpoint.calls[0].headers["authorization"].startswith("Basic ")


def test_refresh_rejects_bad_body(client):
    assert client.post("/qbo/refresh", json={"refresh_token": 5}).status_code == 400
    assert client.post("/qbo/refresh", content=b"not json").status_code == 400
