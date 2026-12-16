"""Bearer-token verification for a hosted Yoraito MCP server.

The local tools run on stdio and need no login. A hosted server (Claude.ai web, or any remote MCP client)
is the resource-server half of OAuth: the organization's identity provider (Entra ID, Google, Auth0, ...)
issues the token, and this module verifies it against the provider's published keys, issuer, audience and
scopes. A pack reads the caller through ``yoraito_core.mcp.pack.PackContext``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import jwt
from jwt import PyJWKClient
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings

ISSUER = "YORAITO_MCP_ISSUER"
JWKS_URL = "YORAITO_MCP_JWKS_URL"
RESOURCE_URL = "YORAITO_MCP_RESOURCE_URL"
AUDIENCE = "YORAITO_MCP_AUDIENCE"
SCOPES = "YORAITO_MCP_SCOPES"
ALLOWED_HOSTS = "YORAITO_MCP_ALLOWED_HOSTS"


@dataclass(frozen=True)
class HttpAuth:
    """What a server needs to verify a bearer token from the organization's OAuth provider."""

    issuer: str
    jwks_url: str
    resource_url: str
    audience: str
    scopes: tuple[str, ...] = ()


def settings_from_env(env: Mapping[str, str] | None = None) -> HttpAuth | None:
    """The HTTP auth settings, or None when none are configured (stdio/local use)."""
    values = os.environ if env is None else env
    issuer = values.get(ISSUER, "").strip()
    jwks = values.get(JWKS_URL, "").strip()
    resource = values.get(RESOURCE_URL, "").strip()
    audience = values.get(AUDIENCE, "").strip()
    if not any((issuer, jwks, resource, audience)):
        return None
    missing = [name for name, value in ((ISSUER, issuer), (JWKS_URL, jwks), (RESOURCE_URL, resource)) if not value]
    if missing:
        raise ValueError(f"HTTP auth is partly configured; set {', '.join(missing)} as well")
    scopes = tuple(scope for scope in (part.strip() for part in values.get(SCOPES, "").split(",")) if scope)
    return HttpAuth(issuer=issuer, jwks_url=jwks, resource_url=resource,
                    audience=audience or resource, scopes=scopes)


def allowed_hosts_from_env(env: Mapping[str, str] | None = None) -> list[str]:
    """Host headers the streamable-HTTP transport accepts, for DNS-rebinding protection behind a proxy."""
    values = os.environ if env is None else env
    return [host.strip() for host in values.get(ALLOWED_HOSTS, "").split(",") if host.strip()]


def auth_settings(config: HttpAuth) -> AuthSettings:
    """The protected-resource metadata a remote MCP client reads to find the authorization server."""
    return AuthSettings(
        issuer_url=config.issuer,
        resource_server_url=config.resource_url,
        required_scopes=list(config.scopes),
        validate_token_resource=True,
    )


class JWKSVerifier(TokenVerifier):
    """Verify a JWT against the identity provider's published keys, issuer and audience."""

    algorithms = ("RS256", "RS384", "RS512", "ES256", "ES384", "PS256")

    def __init__(self, config: HttpAuth, key_resolver: Callable[[str], Any] | None = None) -> None:
        self.config = config
        self._client = PyJWKClient(config.jwks_url, cache_keys=True) if key_resolver is None else None
        self._resolve = key_resolver or self._key

    def _key(self, token: str) -> Any:
        if self._client is None:  # a key_resolver was given, so this is never called; fail loudly if it is
            raise RuntimeError("no JWKS client configured")
        return self._client.get_signing_key_from_jwt(token).key

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = self._resolve(token)
            claims = jwt.decode(
                token, key, algorithms=list(self.algorithms), audience=self.config.audience,
                issuer=self.config.issuer, options={"require": ["exp", "iss", "aud"]},
            )
        except Exception:
            return None
        scopes = scopes_in(claims)
        if not set(self.config.scopes).issubset(scopes):
            return None
        client_id = str(claims.get("azp") or claims.get("client_id") or claims.get("appid") or "unknown")
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=sorted(scopes),
            expires_at=int(claims["exp"]) if claims.get("exp") is not None else None,
            resource=self.config.resource_url,
            subject=str(claims["sub"]) if claims.get("sub") is not None else None,
            claims=claims,
        )


def scopes_in(claims: Mapping[str, Any]) -> set[str]:
    """The scopes in a token, from ``scope`` (space-separated) or ``scp`` (a list)."""
    raw = claims.get("scope") or claims.get("scp") or ""
    if isinstance(raw, str):
        return set(raw.split())
    if isinstance(raw, (list, tuple)):
        return {str(scope) for scope in raw}
    return set()
