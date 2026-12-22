"""MCP stdio transport over :class:`anymcp.host.Host`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
import logging
import os
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .host import Host, HostError, dumps, error_record, error_reply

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

    def call(self, name: str, arguments: Mapping[str, Any] | None,
             before_start: Callable[[], object] = lambda: None) -> types.CallToolResult:
        arguments = dict(arguments or {})
        try:
            if self.mode == "direct":
                if name not in self._direct:
                    raise HostError("UNKNOWN_TOOL", f"no tool {name!r}")
                text = self.host.call_text(self._direct[name], arguments, before_start=before_start)
            else:
                text = self._compact(name, arguments, before_start)
            failed = False
        except Exception as error:
            if error_record(error)["code"] == "INTERNAL":
                _log.exception("tool %s failed", name)
            text, failed = error_reply(error, self.host.limit), True
        # Text only: also sending structured content would double what the model reads.
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=failed)

    def domain(self, name: str, arguments: Mapping[str, Any] | None) -> str | None:
        """The domain whose session a tool call would use."""

        operation = self._direct.get(name) if self.mode == "direct" else (arguments or {}).get("operation")
        domain = operation.partition(".")[0] if isinstance(operation, str) else None
        return domain if domain in self.host.domains else None

    def writes(self, name: str, arguments: Mapping[str, Any] | None) -> bool:
        operation = self._direct.get(name) if self.mode == "direct" else (arguments or {}).get("operation")
        try:
            return self.host.operation(operation).effect == "write"
        except HostError:
            return False  # the call itself gives the refusal

    def _compact(self, name: str, arguments: dict[str, Any], before_start: Callable[[], object]) -> str:
        tool = next((item for item in COMPACT_TOOLS if item.name == name), None)
        if tool is None:
            raise HostError("UNKNOWN_TOOL", f"no tool {name!r}")
        from jsonschema import Draft202012Validator

        problem = next(Draft202012Validator(tool.input_schema).iter_errors(arguments), None)
        if problem is not None:
            raise HostError("BAD_ARGUMENTS", f"{problem.json_path}: {problem.message[:300]}")
        if name in ("any_read", "any_run"):
            return self.host.call_text(arguments["operation"], arguments.get("arguments"), reading=name == "any_read",
                                       before_start=before_start)
        text = dumps(self.host.find(arguments.get("query", ""), arguments.get("domain")) if name == "any_find"
                     else self.host.describe(arguments["names"]))
        if len(text.encode("utf-8")) > self.host.limit:
            raise HostError("RESULT_TOO_LARGE", "ask for fewer names at a time")
        return text


def _refuse_if_cancelled() -> None:
    try:
        anyio.from_thread.check_cancelled()
    except BaseException:
        # A plain refusal: raising the cancellation itself out of a worker
        # thread would end the server.  The client no longer reads the reply.
        raise HostError("CANCELLED", "cancelled before it started") from None


def build_server(tools: Tools) -> Server:
    # Calls to one domain queue here and not in a worker thread, so that they
    # take no thread from other domains and a cancelled one never starts.
    queues = {domain: anyio.Lock() for domain in tools.host.domains}
    # At most one call runs per domain, so this always leaves a thread for each.
    running = anyio.CapacityLimiter(len(queues) + 1)
    looking = anyio.CapacityLimiter(40)
    writing = anyio.Lock()

    async def list_tools(_context: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=list(tools.tools))

    async def call_tool(_context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        # Engineering calls block; keep the protocol loop free to answer.
        domain = tools.domain(params.name, params.arguments)
        writes = False
        if domain:
            if not tools.host.loaded(domain):
                await anyio.to_thread.run_sync(tools.writes, params.name, params.arguments, limiter=looking)
            writes = tools.writes(params.name, params.arguments)
        # A write waits for other writes first, and only then takes its domain.
        async with writing if writes else nullcontext(), queues[domain] if domain else nullcontext():
            return await anyio.to_thread.run_sync(tools.call, params.name, params.arguments, _refuse_if_cancelled,
                                                  limiter=running if domain else looking)

    return Server("anymcp", version=__version__, instructions=tools.instructions,
                  on_list_tools=list_tools, on_call_tool=call_tool)


def serve(host: Host, mode: str = "compact") -> None:
    async def run() -> None:
        # The SDK (2.2 or later) keeps the protocol pipes away from printing
        # libraries and from the worker processes that solvers start.  Loading
        # and closing providers belongs inside it too.
        async with stdio_server() as (read, write):
            try:
                server = build_server(Tools(host, mode))
                await server.run(read, write, server.create_initialization_options())
            finally:
                host.close()

    try:
        anyio.run(run)
    finally:
        # The SDK has given stdout back.  Text that Python or a C library still
        # holds in a buffer must not follow the last reply.
        os.dup2(2, 1)
