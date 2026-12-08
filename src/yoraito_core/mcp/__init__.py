"""Shared scaffold for Yoraito MCP servers.

Each Yoraito tool (sync, recon, evidence, ...) ships a pack of MCP tools that
talk to its own local daemon. This package holds what they all share:

* :data:`AI_BOUNDARY`: the rules every server gives the AI client, chiefly that
  numbers come from tools, never from the model;
* :class:`ToolAudit`: an append-only, hash-chained log of every tool call;
* :class:`DaemonClient`: calls a tool's daemon on 127.0.0.1 with the
  per-install key, and turns its errors into messages an AI can act on;
* :func:`create_server` and :func:`audited`: build an ``MCPServer`` and wrap
  tools so each call is logged and fails cleanly;
* :func:`serve_stdio`: run a server over explicit stdin/stdout, including from a
  PyInstaller one-file build.

The MCP SDK is an optional dependency: ``pip install yoraito-core[mcp]``.
Only :func:`create_server` and :func:`audited` need it.
"""

from .audit import ToolAudit
from .boundary import AI_BOUNDARY, server_instructions
from .daemon import DaemonClient, DaemonError, DaemonNotRunning
from .values import jsonable

__all__ = [
    "AI_BOUNDARY",
    "DaemonClient",
    "DaemonError",
    "DaemonNotRunning",
    "ToolAudit",
    "audited",
    "create_server",
    "jsonable",
    "serve_stdio",
    "server_instructions",
]


def __getattr__(name: str):
    # The server helpers import the MCP SDK; load them only when asked for.
    if name in ("create_server", "audited", "serve_stdio"):
        from . import server

        return getattr(server, name)
    raise AttributeError(name)
