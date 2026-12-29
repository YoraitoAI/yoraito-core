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


def serve_stdio(server: MCPServer) -> None:
    """Run an MCPServer over this process's stdin/stdout.

    The SDK's default stdio transport claims file descriptors 0 and 1 and
    diverts them while it serves the wire. A PyInstaller one-file launcher
    re-executes itself, and in that layout the diversion can leave the first
    response buffered until stdin closes, which looks like a hung MCP client.
    Passing explicit streams skips the diversion and works in a normal Python
    process and in a one-file build.

    MCP messages are UTF-8. ``sys.stdin`` and ``sys.stdout`` use the system's
    code page on Windows, where one character outside it (a rupee sign, a name
    in another script) ended the writer and left the caller waiting for ever,
    so the streams are opened again as UTF-8.
    """
    import io
    import sys

    import anyio
    from mcp.server.stdio import stdio_server

    if sys.stdin is None or sys.stdout is None:
        raise RuntimeError("MCP stdio needs a console stdin and stdout")

    async def run() -> None:
        async with stdio_server(
            stdin=anyio.wrap_file(io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")),
            stdout=anyio.wrap_file(io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")),
        ) as (read_stream, write_stream):
            await server._lowlevel_server.run(
                read_stream,
                write_stream,
                server._lowlevel_server.create_initialization_options(),
            )

    anyio.run(run)


_TOOL_TYPES = {"string": str, "number": float, "integer": int, "boolean": bool, "object": dict, "array": list}


def register_registry(server: MCPServer, registry, audit: ToolAudit | None = None,
                      allow_side_effects: bool = False) -> list[str]:
    """Expose every tool in a :class:`yoraito_core.tools.ToolRegistry` on an MCP server.

    The handler keeps the registry's schema, validation, redaction and side-effect gate. One
    definition then serves MCP, direct calls and the agent.
    """
    def make(tool):
        def handler(**kwargs):
            def on_call(call):
                if audit is not None:
                    audit.record(call.name, call.arguments, "ok" if call.ok else "error",
                                 datetime.now(timezone.utc), summary=call.summary, error=call.error)
            result = registry.invoke(tool.name, kwargs, allow_side_effects=allow_side_effects, on_call=on_call)
            if not result.ok:
                raise ToolError(result.error)
            return jsonable(result.value)

        properties = (tool.parameters or {}).get("properties", {}) or {}
        required = set((tool.parameters or {}).get("required", []) or [])
        parameters = []
        for name, spec in properties.items():
            if not name.isidentifier():
                raise ValueError(f"tool {tool.name!r}: argument {name!r} is not a Python identifier")
            annotation = _TOOL_TYPES.get((spec or {}).get("type"), str)
            default = inspect.Parameter.empty if name in required else None
            parameters.append(inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                default=default, annotation=annotation))
        handler.__signature__ = inspect.Signature(parameters)
        handler.__name__ = tool.name
        handler.__doc__ = tool.description
        return handler

    names = []
    for tool in registry.all():
        server.add_tool(make(tool), name=tool.name, description=tool.description)
        names.append(tool.name)
    return names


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


def audited(audit: ToolAudit, name: str,
            expected: tuple[type[Exception], ...] = ()) -> Callable[[Callable], Callable]:
    """Log every call of the wrapped tool, make its result JSON-safe, and turn
    daemon and validation errors into :class:`ToolError` messages for the AI.

    ``expected``: a source system's own error types whose messages are written
    for the person. The MCP SDK sends the text of a ToolError and hides the text
    of any other exception, so without this they would only read "Error
    executing tool ..." and not why."""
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
            except (DaemonError, ValueError, TimeoutError, KeyError, *expected) as exc:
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
