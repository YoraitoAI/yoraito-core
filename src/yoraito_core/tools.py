"""A small tool registry with JSON schemas and an audited invocation path.

The tools in the ecosystem expose the same shape: a name, a description, a JSON schema and a
handler. The MCP servers, the agent runner and the local web apps each build that shape slightly
differently. This is the shared one.

It does not depend on the MCP SDK, a web framework or a model provider. It can drive ``create_server``
from :mod:`yoraito_core.mcp`, an agent loop, or a plain script.

Safety rules that are built in:

- arguments are validated against the schema before the handler runs;
- a tool that changes something must be marked ``side_effects=True`` and is refused unless the caller
  allows it;
- the audit hook receives the arguments with secrets redacted, never the raw ones.
"""

from __future__ import annotations

import contextlib

import inspect
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from .redact import redact_payload

_JSON_TYPES = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate(schema: dict, arguments: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(arguments, dict):
        return ["arguments must be an object"]
    properties = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in arguments or arguments[name] is None:
            errors.append(f"missing required argument: {name}")
    for name, value in arguments.items():
        spec = properties.get(name)
        if spec is None:
            if schema.get("additionalProperties") is False:
                errors.append(f"unexpected argument: {name}")
            continue
        if value is None and spec.get("nullable"):
            continue
        expected = spec.get("type")
        if expected is None:
            continue
        types = expected if isinstance(expected, list) else [expected]
        python_types = tuple(_JSON_TYPES[t] for t in types if t in _JSON_TYPES)
        if python_types and not isinstance(value, python_types):
            errors.append(f"{name}: expected {expected}, got {type(value).__name__}")
            continue
        if "enum" in spec and value not in spec["enum"]:
            errors.append(f"{name}: {value!r} is not one of {spec['enum']}")
    return errors


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Any]
    side_effects: bool = False
    read_only: bool = True
    tags: tuple[str, ...] = ()
    output_contract: dict | None = None

    def schema(self, style: str = "mcp") -> dict:
        if style == "mcp":
            return {"name": self.name, "description": self.description, "inputSchema": self.parameters}
        if style == "openai":
            return {"type": "function", "function": {
                "name": self.name, "description": self.description, "parameters": self.parameters}}
        raise ValueError(f"unknown schema style: {style!r}")

    def invoke(self, arguments: dict | None = None) -> Any:
        return self.handler(**(arguments or {}))


@dataclass
class ToolCall:
    name: str
    arguments: Any
    started_at: str
    finished_at: str
    ok: bool
    error: str = ""
    summary: str = ""


@dataclass
class ToolResult:
    ok: bool
    value: Any = None
    error: str = ""
    call: ToolCall | None = None


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools or ():
            self.register(tool)

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self._tools[tool.name] = tool
        return tool

    def tool(self, name: str | None = None, description: str = "", parameters: dict | None = None,
             side_effects: bool = False, read_only: bool = True, tags: tuple[str, ...] = (),
             output_contract: dict | None = None):
        """Decorator: register a function as a tool."""
        def decorate(function: Callable) -> Callable:
            schema = parameters or _schema_from_signature(function)
            self.register(Tool(
                name=name or function.__name__,
                description=description or (inspect.getdoc(function) or "").split("\n")[0],
                parameters=schema,
                handler=function,
                side_effects=side_effects,
                read_only=read_only,
                tags=tags,
                output_contract=output_contract,
            ))
            return function
        return decorate

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as error:
            raise KeyError(f"unknown tool: {name}") from error

    def list(self, style: str = "mcp", tags: Iterable[str] | None = None,
             read_only: bool | None = None) -> list[dict]:
        wanted = set(tags or ())
        out = []
        for tool in self._tools.values():
            if wanted and not wanted & set(tool.tags):
                continue
            if read_only is not None and tool.read_only != read_only:
                continue
            out.append(tool.schema(style))
        return out

    def invoke(self, name: str, arguments: dict | None = None, allow_side_effects: bool = False,
               on_call: Callable[[ToolCall], None] | None = None) -> ToolResult:
        arguments = arguments or {}
        started = _now()
        try:
            tool = self.get(name)
        except KeyError as error:
            return ToolResult(False, error=str(error), call=ToolCall(name, redact_payload(arguments), started, _now(), False, str(error)))

        if tool.side_effects and not allow_side_effects:
            error = f"{name} changes data and was not allowed by the caller"
            call = ToolCall(name, redact_payload(arguments), started, _now(), False, error)
            if on_call:
                on_call(call)
            return ToolResult(False, error=error, call=call)

        errors = _validate(tool.parameters, arguments)
        if errors:
            error = "; ".join(errors)
            call = ToolCall(name, redact_payload(arguments), started, _now(), False, error)
            if on_call:
                on_call(call)
            return ToolResult(False, error=error, call=call)

        try:
            value = tool.handler(**arguments)
            ok, error = True, ""
        except Exception as exc:  # the registry reports, it does not crash the caller
            value, ok, error = None, False, f"{type(exc).__name__}: {exc}"
        call = ToolCall(name, redact_payload(arguments), started, _now(), ok, error,
                        summary=str(value)[:200] if ok else "")
        if on_call:
            with contextlib.suppress(Exception):  # a tool-call observer that fails must not stop the run
                on_call(call)
        return ToolResult(ok, value=value, error=error, call=call)


def _schema_from_signature(function: Callable) -> dict:
    signature = inspect.signature(function)
    annotations = {"str": "string", "int": "integer", "float": "number", "bool": "boolean",
                   "dict": "object", "list": "array"}
    properties, required = {}, []
    for name, parameter in signature.parameters.items():
        annotation = parameter.annotation
        type_name = annotations.get(getattr(annotation, "__name__", str(annotation)), "string")
        properties[name] = {"type": type_name}
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required}
