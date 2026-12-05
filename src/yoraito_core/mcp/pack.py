"""The contract between a Yoraito tool and the shared MCP server.

A pack is one ``register(server, context)`` function advertised by a ``yoraito.mcp_packs`` entry point. The
protocols here are duck-typed: a tool does not import ``yoraito-mcp``. ``PackContext`` is the per-request
identity a hosted server adds; on local stdio it is empty.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable
from typing import Any, Protocol, TypeVar

from .audit import ToolAudit

F = TypeVar("F", bound=Callable[..., Any])


class PackServer(Protocol):
    """The ``server`` a pack's ``register`` receives.

    ``tool``, ``resource`` and ``prompt`` take the same arguments as
    ``mcp.server.mcpserver.MCPServer``'s decorators, so code written for a
    standalone MCPServer works unchanged. ``skill`` adds a SKILL.md as a
    resource and lists it in the server's instructions.
    """

    def tool(self, name: str | None = None, **options: Any) -> Callable[[F], F]: ...

    def resource(self, uri: str, **options: Any) -> Callable[[F], F]: ...

    def prompt(self, name: str | None = None, **options: Any) -> Callable[[F], F]: ...

    def skill(self, source: str | os.PathLike[str] | Traversable) -> str: ...


@dataclass(frozen=True)
class PackContext:
    """The ``context`` a pack's ``register`` receives.

    ``contract``: the contract version the server speaks.
    ``audit``: the shared, hash-chained log.
    ``log``: a logger that writes to stderr; stdout carries the MCP protocol.
    ``access_token``: on a hosted HTTP server, the caller's ``AccessToken``;
    None on local stdio. Read it inside a tool, not in ``register``.
    """

    contract: int
    audit: ToolAudit
    log: logging.Logger

    @property
    def access_token(self):
        from mcp.server.auth.middleware.auth_context import get_access_token

        return get_access_token()

    def claim(self, name: str, default: Any = None) -> Any:
        """One claim from the caller's token, or ``default`` when there is no token."""
        token = self.access_token
        return (token.claims or {}).get(name, default) if token else default

    @property
    def tenant_id(self) -> str | None:
        """The caller's tenant, from the ``tenant_id`` claim."""
        value = self.claim("tenant_id")
        return str(value) if value is not None else None

    @property
    def roles(self) -> set[str]:
        """The caller's roles, from the ``roles`` claim (a list or a space-separated string)."""
        value = self.claim("roles") or []
        if isinstance(value, str):
            return set(value.split())
        if isinstance(value, (list, tuple)):
            return {str(role) for role in value}
        return set()

    def has_scope(self, scope: str) -> bool:
        """Whether the caller's token carries ``scope``. Local stdio has no token, so this is False."""
        token = self.access_token
        return bool(token and scope in token.scopes)


class Register(Protocol):
    """The function an entry point names."""

    def __call__(self, server: PackServer, context: PackContext) -> None: ...


def skill_file(package: str, name: str) -> Traversable:
    """A SKILL.md shipped inside ``package``, for ``server.skill``."""
    return files(package).joinpath(name)
