"""Streamable-HTTP transport for a Yoraito MCP server.

The local clients start a server on stdio. A hosted server (Claude.ai web) uses this module: it mounts the
MCP SDK's streamable-HTTP app, adds a public ``/health`` and, when ``allowed_hosts`` is given, enables the
SDK's DNS-rebinding protection for the public host names.
"""

from __future__ import annotations

from typing import Callable

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route


def build_http_app(server: MCPServer, *, host: str = "127.0.0.1", allowed_hosts: list[str] | None = None,
                   health: Callable[[], dict] | None = None) -> Starlette:
    """The streamable-HTTP app, with a public /health beside the authenticated MCP endpoint."""
    transport = None
    if allowed_hosts:
        transport = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts)
    mcp_app = server.streamable_http_app(host=host, transport_security=transport)

    async def health_route(request):
        return JSONResponse(health() if health else {"ok": True})

    # Health sits outside the MCP app so a load balancer can reach it without a bearer token.
    return Starlette(routes=[Route("/health", health_route, methods=["GET"]), Mount("/", app=mcp_app)])


def run_http(server: MCPServer, host: str, port: int, *, allowed_hosts: list[str] | None = None,
             health: Callable[[], dict] | None = None) -> None:
    """Serve the server over streamable HTTP until stopped."""
    import uvicorn

    uvicorn.run(build_http_app(server, host=host, allowed_hosts=allowed_hosts, health=health),
                host=host, port=port, log_level="warning")
