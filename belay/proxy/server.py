"""MCP-facing server surface presented to the agent (spec §3, Appendix C).

Belay is an MCP server toward the agent. `BelayProxyServer` advertises the
upstream's tools with Belay's I/O extensions and runs every `call_tool`
through `belay.proxy.lifecycle.Lifecycle` (resolve -> plan -> policy ->
approval -> execute) before delegating the actual call to the upstream
client. Every call emits its ledger events; `contract_missing` and other
spec §11 errors surface as structured MCP tool errors rather than a raw
traceback, and a `pause` verdict (spec §7) surfaces as a structured,
non-error `pending_approval` result instead of either.
"""

from __future__ import annotations

import json
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

import anyio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from belay.contracts.model import ContractSet
from belay.errors import BelayError
from belay.executor.saga import UpstreamToolError
from belay.ledger.store import LedgerStore
from belay.policy.model import PolicyDoc, default_policy
from belay.proxy.lifecycle import Lifecycle
from belay.proxy.upstream import Upstream

_RESERVED_ARG_SCHEMAS: dict[str, dict[str, str]] = {
    "_belay_intent": {
        "type": "string",
        "description": "Belay: subgoal label (belay rewind --intent).",
    },
    "_belay_test_ref": {
        "type": "string",
        "description": "Belay: test reference (belay causal).",
    },
}
_PENDING_APPROVAL_SCHEMA = {
    "type": "object",
    "required": ["status", "approval_id", "poll_after_ms"],
    "properties": {
        "status": {"const": "pending_approval"},
        "approval_id": {"type": "string"},
        "poll_after_ms": {"type": "integer"},
        "explanation": {"type": "object"},
    },
}


def _declare_tool_schemas(tool: Tool) -> Tool:
    """Advertise reserved arguments and the pending approval response (§7.3)."""
    schema = dict(tool.inputSchema or {"type": "object"})
    properties = dict(schema.get("properties") or {})
    for key, prop_schema in _RESERVED_ARG_SCHEMAS.items():
        properties.setdefault(key, prop_schema)
    schema["properties"] = properties
    updates: dict[str, Any] = {"inputSchema": schema}
    if tool.outputSchema is not None:
        # A separate schema resource keeps upstream local $refs rooted in
        # the upstream schema after it becomes one branch of the union.
        upstream = {"$id": "urn:belay:upstream-output", **tool.outputSchema}
        updates["outputSchema"] = {
            "type": "object",
            "anyOf": [upstream, _PENDING_APPROVAL_SCHEMA],
        }
    return tool.model_copy(update=updates)


class BelayProxyServer:
    """The agent-facing gateway, with one lifecycle and a shared contract set."""

    def __init__(
        self,
        upstream: Upstream,
        contract_set: ContractSet,
        ledger: LedgerStore,
        session_id: str,
        unsafe_passthrough_tools: frozenset[str] = frozenset(),
        policy: PolicyDoc | None = None,
        intent_contract: Any = None,
        *,
        serialize_calls: bool = False,
    ) -> None:
        self._upstream = upstream
        self._call_lock: AbstractAsyncContextManager[None] = (
            anyio.Lock() if serialize_calls else nullcontext()
        )
        self.lifecycle = Lifecycle(
            contract_set=contract_set,
            unsafe_passthrough_tools=unsafe_passthrough_tools,
            ledger=ledger,
            session_id=session_id,
            policy=policy if policy is not None else default_policy(),
            intent_contract=intent_contract,
        )
        self._server: Server[Any, Any] = Server("belay")
        self._register_handlers()

    @property
    def mcp_server(self) -> Server[Any, Any]:
        return self._server

    def _register_handlers(self) -> None:
        @self._server.list_tools()  # type: ignore[untyped-decorator, no-untyped-call]
        async def _list_tools() -> list[Tool]:
            tools = await self._upstream.list_tools()
            return [_declare_tool_schemas(tool) for tool in tools]

        @self._server.call_tool()  # type: ignore[untyped-decorator]
        async def _call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
            async with self._call_lock:
                return await self._govern_tool_call(name, arguments)

    async def _govern_tool_call(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        annotations = self._upstream.annotations_for(name)
        read_only_hint = bool(annotations and annotations.readOnlyHint)

        # `_belay_intent`/`_belay_test_ref`: optional, reserved arg keys an agent
        # can set to label which subgoal a call belongs to (see `belay rewind
        # --intent`) and which test demonstrates it was necessary (see `belay
        # causal`) -- adoption/DX, not spec-numbered. Stripped here so the
        # upstream never sees them; recorded on the ledger's `plan_created`
        # event instead.
        call_args = dict(arguments)
        intent_id = call_args.pop("_belay_intent", None)
        test_ref = call_args.pop("_belay_test_ref", None)

        async def executor(tool: str, args: dict[str, Any]) -> CallToolResult:
            return await self._upstream.call_tool(tool, args)

        try:
            result = await self.lifecycle.govern_and_execute(
                name,
                call_args,
                read_only_hint=read_only_hint,
                executor=executor,
                intent_id=intent_id,
                test_ref=test_ref,
            )
        except BelayError as exc:
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(exc.to_dict()))],
                isError=True,
            )
        except UpstreamToolError as exc:
            result = exc.result
        if isinstance(result, CallToolResult):
            # E16: fold the allow-path Explanation into `meta` (MCP's
            # out-of-band extension field, spec-exempt from the tool's
            # declared `outputSchema`) -- NOT `structuredContent`, which
            # real upstreams often validate strictly
            # (`additionalProperties: false`); putting it there broke
            # every such upstream (found wrapping the real
            # `@modelcontextprotocol/server-filesystem`). `content`/
            # `structuredContent` stay untouched either way.
            explanation = self.lifecycle.last_explanation
            if explanation is not None:
                meta = dict(result.meta or {})
                meta.setdefault("belay/explanation", explanation)
                result = result.model_copy(update={"meta": meta})
            return result
        # A structured, non-error status payload (spec §7.3
        # `pending_approval`). The output schema advertises this shape
        # alongside the tool's successful upstream response.
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result))],
            structuredContent=result,
            isError=False,
        )

    async def run_stdio(self) -> None:
        """Serve over stdio (E3's minimum required transport, spec Appendix C)."""
        async with stdio_server() as (read_stream, write_stream):
            await self._server.run(
                read_stream, write_stream, self._server.create_initialization_options()
            )
