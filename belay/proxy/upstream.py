"""MCP client toward the real tool servers (spec §3, Appendix C).

Belay is an MCP client to the wrapped tool server: it launches it as a
stdio subprocess (E3 minimum transport; HTTP streamable is a documented
follow-up, see docs/adr/0003-e3-proxy-l1.md) and speaks MCP to it via the
official SDK's `ClientSession`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult, Tool, ToolAnnotations

from belay.proxy.config import WrapConfig, qualified_tool


class Upstream(Protocol):
    async def list_tools(self) -> list[Tool]: ...

    def annotations_for(self, tool: str) -> ToolAnnotations | None: ...

    async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult: ...


class UpstreamClient:
    """A live MCP client session to one wrapped tool server."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session
        self._tools_by_name: dict[str, Tool] = {}

    async def list_tools(self) -> list[Tool]:
        """List (and cache) the upstream's tools, for `list_tools` passthrough."""
        result = await self._session.list_tools()
        self._tools_by_name = {tool.name: tool for tool in result.tools}
        return result.tools

    def annotations_for(self, tool: str) -> ToolAnnotations | None:
        """MCP annotations of a previously-listed tool (spec §4.6, Appendix C)."""
        cached = self._tools_by_name.get(tool)
        return cached.annotations if cached is not None else None

    async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult:
        return await self._session.call_tool(tool, args)


@asynccontextmanager
async def connect_stdio(
    command: str, args: list[str], env: dict[str, str] | None = None, *, cwd: str | None = None
) -> AsyncIterator[UpstreamClient]:
    """Launch `command args...` as a stdio MCP server and connect a client to it.

    `env` is merged over the SDK's safe-subset default environment (it does
    not, by itself, inherit the full parent environment) — Belay passes its
    own `os.environ` through here so the upstream subprocess sees the same
    configuration (e.g. `examples/fs-server`'s `BELAY_FS_ROOT`) as `belay run`.
    """
    params = StdioServerParameters(command=command, args=args, env=env, cwd=cwd)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        client = UpstreamClient(session)
        await client.list_tools()
        yield client


class UpstreamGroup:
    """Route qualified MCP names to independent sessions."""

    def __init__(self, clients: dict[str, UpstreamClient]) -> None:
        self._clients = clients

    async def list_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        for namespace, client in self._clients.items():
            tools.extend(
                tool.model_copy(update={"name": qualified_tool(namespace, tool.name)})
                for tool in await client.list_tools()
            )
        return tools

    def annotations_for(self, tool: str) -> ToolAnnotations | None:
        namespace, _, raw_tool = tool.partition("__")
        client = self._clients.get(namespace)
        return client.annotations_for(raw_tool) if client is not None and raw_tool else None

    async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult:
        namespace, _, raw_tool = tool.partition("__")
        client = self._clients.get(namespace)
        if client is None or not raw_tool:
            raise ValueError(f"No upstream route for tool {tool!r}")
        return await client.call_tool(raw_tool, args)


@asynccontextmanager
async def connect_upstreams(
    config: WrapConfig, env: dict[str, str] | None = None
) -> AsyncIterator[Upstream]:
    if config.upstream is not None:
        async with connect_stdio(config.upstream.command, config.upstream.args, env=env) as client:
            yield client
        return

    async with AsyncExitStack() as stack:
        clients = {}
        for namespace, upstream in config.upstreams.items():
            clients[namespace] = await stack.enter_async_context(
                connect_stdio(upstream.command, upstream.args, env=env, cwd=upstream.cwd)
            )
        yield UpstreamGroup(clients)
