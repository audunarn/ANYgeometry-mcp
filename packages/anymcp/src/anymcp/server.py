"""MCP stdio transport over :class:`anymcp.host.Host`."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .host import Host, HostError, dumps, error_record

_log = logging.getLogger("anymcp")

INSTRUCTIONS = (
    "Engineering tools for geometry, meshing, finite elements and results. "
    "First any_find to see the domains, then any_describe(['<domain>']) for its guide, "
    "then any_describe(['<domain>.<operation>']) for exact arguments. "
    "Units are SI unless an argument says otherwise. Never invent engineering values: ask the user. "
    "Report numbers only from results. A refusal states why; correct the cause, do not guess around it."
)

_ARGUMENTS = {"type": "object", "description": "Arguments as given by any_describe"}
_OPERATION = {"type": "string", "description": "'domain.operation'"}


def _schema(properties: Mapping[str, Any], *required: str) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": dict(properties), "required": list(required)}


def _annotations(effect: str) -> types.ToolAnnotations:
    return types.ToolAnnotations(read_only_hint=effect == "read", destructive_hint=effect == "write",
                                 idempotent_hint=effect == "read", open_world_hint=False)


COMPACT_TOOLS = (
    types.Tool(name="any_find", description="List the engineering domains, or search operations by words. Start here.",
               input_schema=_schema({"query": {"type": "string", "description": "Words, e.g. 'mesh quality'"},
                                     "domain": {"type": "string"}}), annotations=_annotations("read")),
    types.Tool(name="any_describe", description="Give the guide of a domain ('fem') or the argument schema of operations ('fem.solve').",
               input_schema=_schema({"names": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12}}, "names"),
               annotations=_annotations("read")),
    types.Tool(name="any_read", description="Run an operation with effect 'read'. Changes nothing.",
               input_schema=_schema({"operation": _OPERATION, "arguments": _ARGUMENTS}, "operation"), annotations=_annotations("read")),
    types.Tool(name="any_run", description="Run an operation with effect 'edit', 'compute' or 'write'. "
               "Edits stay in memory until a write operation saves them.",
               input_schema=_schema({"operation": _OPERATION, "arguments": _ARGUMENTS}, "operation"), annotations=_annotations("write")),
)


class Tools:
    """The tool list and dispatch for one mode."""

    def __init__(self, host: Host, mode: str = "compact") -> None:
        if mode not in ("compact", "direct"):
            raise ValueError("mode must be 'compact' or 'direct'")
        self.host, self.mode = host, mode
        self.instructions = INSTRUCTIONS
        self.tools: tuple[types.Tool, ...] = COMPACT_TOOLS
        self._direct: dict[str, str] = {}
        if mode == "direct":
            made, guides = [], []
            for domain in host.domains:
                try:
                    provider = host.provider(domain)
                except HostError as error:
                    guides.append(f"[{domain}] unavailable: {error}")
                    continue
                guides.append(f"[{domain}] {provider.guide}")
                for item in provider.operations.values():
                    if not host._available(item):
                        continue
                    name = f"{domain}__{item.name}"
                    self._direct[name] = item.full_name
                    made.append(types.Tool(name=name, description=item.summary, input_schema=dict(item.input_schema),
                                           annotations=_annotations(item.effect)))
            self.tools = tuple(made)
            self.instructions = "SI units unless stated. Never invent engineering values: ask the user.\n" + "\n".join(guides)

    def call(self, name: str, arguments: Mapping[str, Any] | None) -> types.CallToolResult:
        arguments = dict(arguments or {})
        try:
            if self.mode == "direct":
                if name not in self._direct:
                    raise HostError("UNKNOWN_TOOL", f"no tool {name!r}")
                result = self.host.call(self._direct[name], arguments)
            else:
                result = self._compact(name, arguments)
            text, failed = dumps(result), False
        except Exception as error:
            record = error_record(error)
            if record["code"] == "INTERNAL":
                _log.exception("tool %s failed", name)
            text, failed = dumps({"error": record}), True
        # Text only: also sending structured content would double what the model reads.
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=failed)

    def _compact(self, name: str, arguments: dict[str, Any]) -> Any:
        tool = next((item for item in COMPACT_TOOLS if item.name == name), None)
        if tool is None:
            raise HostError("UNKNOWN_TOOL", f"no tool {name!r}")
        from jsonschema import Draft202012Validator

        problem = next(Draft202012Validator(tool.input_schema).iter_errors(arguments), None)
        if problem is not None:
            raise HostError("BAD_ARGUMENTS", f"{problem.json_path}: {problem.message[:300]}")
        if name == "any_find":
            return self.host.find(arguments.get("query", ""), arguments.get("domain"))
        if name == "any_describe":
            return self.host.describe(arguments["names"])
        return self.host.call(arguments["operation"], arguments.get("arguments"), reading=name == "any_read")


def build_server(tools: Tools) -> Server:
    async def list_tools(_context: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.tools))

    async def call_tool(_context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        # Engineering calls block; keep the protocol loop free to answer.
        return await anyio.to_thread.run_sync(tools.call, params.name, params.arguments)

    return Server("anymcp", version=__version__, instructions=tools.instructions,
                  on_list_tools=list_tools, on_call_tool=call_tool)


def serve(host: Host, mode: str = "compact") -> None:
    async def run() -> None:
        server = build_server(Tools(host, mode))
        # The SDK (2.2 or later) keeps the protocol pipes away from printing
        # libraries and from the worker processes that solvers start.
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    try:
        anyio.run(run)
    finally:
        host.close()
