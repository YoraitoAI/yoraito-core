"""Hosted MCP auth: settings, JWKS verification and scopes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from yoraito_core.mcp.auth import HttpAuth, JWKSVerifier, allowed_hosts_from_env, auth_settings, settings_from_env


def test_no_auth_settings_means_local_stdio():
    assert settings_from_env({}) is None
    assert allowed_hosts_from_env({}) == []


def test_partial_auth_settings_are_refused():
    with pytest.raises(ValueError, match="YORAITO_MCP_JWKS_URL"):
        settings_from_env({"YORAITO_MCP_ISSUER": "https://issuer.example"})


def test_auth_settings_read_the_environment():
    config = settings_from_env({
        "YORAITO_MCP_ISSUER": "https://issuer.example",
        "YORAITO_MCP_JWKS_URL": "https://issuer.example/jwks",
        "YORAITO_MCP_RESOURCE_URL": "https://mcp.example/mcp",
        "YORAITO_MCP_AUDIENCE": "api://yoraito",
        "YORAITO_MCP_SCOPES": "modeldiff:read, sync:read",
    })
    assert config == HttpAuth(issuer="https://issuer.example", jwks_url="https://issuer.example/jwks",
                              resource_url="https://mcp.example/mcp", audience="api://yoraito",
                              scopes=("modeldiff:read", "sync:read"))
    settings = auth_settings(config)
    assert str(settings.resource_server_url) == "https://mcp.example/mcp"
    assert settings.required_scopes == ["modeldiff:read", "sync:read"]


def _signed(key, **changes):
    now = datetime.now(timezone.utc)
    claims = {
        "iss": "https://issuer.example",
        "aud": "api://yoraito",
        "sub": "user-1",
        "azp": "claude",
        "scope": "modeldiff:read sync:read",
        "tenant_id": "tenant-7",
        "iat": now,
        "exp": now + timedelta(minutes=5),
    } | changes
    return jwt.encode(claims, key, algorithm="RS256")


def _config():
    return HttpAuth(issuer="https://issuer.example", jwks_url="https://issuer.example/jwks",
                    resource_url="https://mcp.example/mcp", audience="api://yoraito",
                    scopes=("modeldiff:read",))


def test_a_valid_token_becomes_an_access_token():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = JWKSVerifier(_config(), key_resolver=lambda token: key.public_key())
    access = asyncio.run(verifier.verify_token(_signed(key)))
    assert access is not None
    assert access.subject == "user-1"
    assert access.client_id == "claude"
    assert access.scopes == ["modeldiff:read", "sync:read"]
    assert access.claims["tenant_id"] == "tenant-7"


@pytest.mark.parametrize("changes", [
    {"aud": "api://someone-else"},
    {"iss": "https://issuer.example/other"},
    {"exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
    {"scope": "sync:read"},
])
def test_a_bad_token_is_refused(changes):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = JWKSVerifier(_config(), key_resolver=lambda token: key.public_key())
    assert asyncio.run(verifier.verify_token(_signed(key, **changes))) is None
