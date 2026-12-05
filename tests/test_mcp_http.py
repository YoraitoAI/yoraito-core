"""Hosted MCP HTTP app: health, auth and protected-resource metadata."""

from __future__ import annotations

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from yoraito_core.mcp.http import build_http_app


class Verifier:
    async def verify_token(self, token):
        return None


def test_health_is_public_and_mcp_needs_a_token():
    auth = AuthSettings(issuer_url="https://issuer.example", resource_server_url="https://mcp.example/mcp",
                        required_scopes=["modeldiff:read"], validate_token_resource=True)
    server = MCPServer("test", auth=auth, token_verifier=Verifier())
    app = build_http_app(server, health=lambda: {"ok": True, "packs": []})
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200 and health.json() == {"ok": True, "packs": []}
    assert client.get("/mcp").status_code == 401
    metadata = client.get("/.well-known/oauth-protected-resource/mcp")
    assert metadata.status_code == 200
    assert metadata.json()["authorization_servers"] == ["https://issuer.example"]
