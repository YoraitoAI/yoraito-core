"""Building an MCP server and wrapping its tools. Needs the MCP SDK (``yoraito-core[mcp]``).

Tool names use letters, digits and underscores only (``sync_pull``, not the
PRD's ``sync.pull``): the MCP spec allows dots, but some clients' model APIs
reject them.
"""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Callable
from datetime import datetime, timezone

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .audit import ToolAudit
from .daemon import DaemonError
from .values import jsonable

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def create_server(name: str, instructions: str, version: str = "") -> MCPServer:
    return MCPServer(name=name, instructions=instructions, version=version)


def _summary(result) -> str:
    if isinstance(result, dict):
        parts = []
        for key in ("tenant_id", "snapshot_id", "status", "started", "path"):
            if key in result:
                parts.append(f"{key}={result[key]}")
        for key in ("rows", "entries", "companies", "changes"):
            if isinstance(result.get(key), list):
                parts.append(f"{key}={len(result[key])}")
        return " ".join(parts)
    return type(result).__name__


def audited(audit: ToolAudit, name: str) -> Callable[[Callable], Callable]:
    """Log every call of the wrapped tool, make its result JSON-safe, and turn
    daemon and validation errors into :class:`ToolError` messages for the AI."""
    if not _TOOL_NAME.match(name):
        raise ValueError(f"tool name {name!r}: use letters, digits, '_' or '-' (max 64)")

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            started = datetime.now(timezone.utc)
            bound = inspect.signature(fn).bind_partial(*args, **kwargs)
            arguments = dict(bound.arguments)
            try:
                result = jsonable(fn(*args, **kwargs))
            except ToolError as exc:
                audit.record(name, arguments, "error", started, error=str(exc))
                raise
            except (DaemonError, ValueError, TimeoutError, KeyError) as exc:
                message = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
                audit.record(name, arguments, "error", started, error=message)
                raise ToolError(message) from None
            except Exception as exc:
                audit.record(name, arguments, "error", started, error=f"{type(exc).__name__}: {exc}")
                raise
            audit.record(name, arguments, "ok", started, summary=_summary(result))
            return result

        wrapper.__yoraito_tool_name__ = name
        return wrapper

    return decorate
