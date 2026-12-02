"""Fast in-memory tests for `BelayProxyServer` (agent-facing MCP surface).

Uses the MCP SDK's in-memory transport
(`mcp.shared.memory.create_connected_server_and_client_session`) to talk a
real `ClientSession` to a real `BelayProxyServer.mcp_server`, backed by a
fake `UpstreamClient` -- this covers the agent-facing half of the proxy
without spawning subprocesses (the subprocess-based, full two-hop stdio
path is covered by `tests/proxy/test_stdio_integration.py`).
"""

from __future__ import annotations

from typing import Any

import pytest
from belay.contracts.model import ContractSet
from belay.ledger.store import LedgerStore
from belay.proxy.server import BelayProxyServer
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeUpstream:
    """A stand-in `UpstreamClient` with two tools, one read-only, one not."""

    def __init__(self) -> None:
        self._tools = {
            "fs.list_files": Tool(
                name="fs.list_files",
                inputSchema={"type": "object", "properties": {}},
                annotations=ToolAnnotations(readOnlyHint=True),
            ),
            "fs.write_file": Tool(
                name="fs.write_file",
                inputSchema={"type": "object", "properties": {}},
                annotations=None,
            ),
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> list[Tool]:
        return list(self._tools.values())

    def annotations_for(self, tool: str) -> ToolAnnotations | None:
        cached = self._tools.get(tool)
        return cached.annotations if cached is not None else None

    async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult:
        self.calls.append((tool, args))
        return CallToolResult(
            content=[TextContent(type="text", text="ok")], structuredContent=None, isError=False
        )


async def test_list_tools_proxies_upstream_tools() -> None:
    upstream = FakeUpstream()
    proxy = BelayProxyServer(
        upstream,  # type: ignore[arg-type]
        ContractSet(contracts={}, set_hash="sha256:empty"),
        LedgerStore(),
        "s_test",
    )
    proxy.lifecycle.start_session("test-fixture")

    async with create_connected_server_and_client_session(proxy.mcp_server) as client:
        result = await client.list_tools()
        assert {t.name for t in result.tools} == {"fs.list_files", "fs.write_file"}


async def test_call_tool_read_only_hint_passes_through_with_no_contract() -> None:
    upstream = FakeUpstream()
    proxy = BelayProxyServer(
        upstream,  # type: ignore[arg-type]
        ContractSet(contracts={}, set_hash="sha256:empty"),
        LedgerStore(),
        "s_test",
    )
    proxy.lifecycle.start_session("test-fixture")

    async with create_connected_server_and_client_session(proxy.mcp_server) as client:
        result = await client.call_tool("fs.list_files", {})
        assert not result.isError
        assert upstream.calls == [("fs.list_files", {})]


async def test_call_tool_paused_by_cap_carries_full_explanation_in_structured_content() -> None:
    """E16 end-to-end: a real MCP `call_tool` against a real paused session returns a
    `CallToolResult` whose `structuredContent` carries the full `Explanation`, readable
    as plain JSON by a standard MCP client -- no Belay-specific parsing needed."""
    from belay.contracts.model import Contract, Effect
    from belay.policy.model import Cap, CapMatch, PolicyDoc

    contract = Contract(
        belay_contract="0.1",
        tool="fs.write_file",
        reversibility="reversible",
        undo={"tool": "fs.write_file", "args": {}},  # type: ignore[arg-type]
        effects=[Effect(type="update", resource="fs.file", count="5")],
    )
    policy = PolicyDoc(caps=[Cap(match=CapMatch(effect="update"), max_count=1, over="pause")])
    upstream = FakeUpstream()
    proxy = BelayProxyServer(
        upstream,  # type: ignore[arg-type]
        ContractSet(contracts={"fs.write_file": contract}, set_hash="sha256:e16"),
        LedgerStore(),
        "s_e16",
        policy=policy,
    )
    proxy.lifecycle.start_session("test-fixture")

    async with create_connected_server_and_client_session(proxy.mcp_server) as client:
        result = await client.call_tool("fs.write_file", {"path": "a", "content": "b"})
        assert not result.isError
        assert result.structuredContent is not None
        assert result.structuredContent["status"] == "pending_approval"

        explanation = result.structuredContent["explanation"]  # plain JSON, no parsing needed
        assert explanation["verdict"] == "pause"
        assert any(d["name"] == "caps" for d in explanation["dimensions"])
        assert "caps[0]" in explanation["headline"]


async def test_call_tool_allow_carries_minimal_explanation_for_symmetry() -> None:
    upstream = FakeUpstream()
    proxy = BelayProxyServer(
        upstream,  # type: ignore[arg-type]
        ContractSet(contracts={}, set_hash="sha256:empty"),
        LedgerStore(),
        "s_test_allow",
    )
    proxy.lifecycle.start_session("test-fixture")

    async with create_connected_server_and_client_session(proxy.mcp_server) as client:
        result = await client.call_tool("fs.list_files", {})
        assert not result.isError
        assert result.meta is not None
        explanation = result.meta["belay/explanation"]
        assert explanation["verdict"] == "allow"
        assert explanation["dimensions"] == []


async def test_call_tool_without_contract_or_hint_is_refused_as_mcp_error() -> None:
    upstream = FakeUpstream()
    proxy = BelayProxyServer(
        upstream,  # type: ignore[arg-type]
        ContractSet(contracts={}, set_hash="sha256:empty"),
        LedgerStore(),
        "s_test",
    )
    proxy.lifecycle.start_session("test-fixture")

    async with create_connected_server_and_client_session(proxy.mcp_server) as client:
        result = await client.call_tool("fs.write_file", {"path": "a", "content": "b"})
        assert result.isError
        assert "contract_missing" in result.content[0].text  # type: ignore[union-attr]
        assert upstream.calls == []


async def test_strict_output_schema_accepts_pending_and_preserves_upstream_result() -> None:
    """@spec("7.3") — an MCP client validating output can read a pending approval."""
    from belay.contracts.model import Contract, Effect

    class StrictOutputUpstream(FakeUpstream):
        async def list_tools(self) -> list[Tool]:
            return [
                self._tools["fs.write_file"].model_copy(
                    update={
                        "outputSchema": {
                            "type": "object",
                            "required": ["written"],
                            "properties": {"written": {"$ref": "#/$defs/count"}},
                            "additionalProperties": False,
                            "$defs": {"count": {"type": "integer"}},
                        }
                    }
                )
            ]

        async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult:
            self.calls.append((tool, args))
            return CallToolResult(content=[], structuredContent={"written": 1})

    upstream = StrictOutputUpstream()
    contract = Contract(
        belay_contract="0.1",
        tool="fs.write_file",
        reversibility="irreversible",
        effects=[Effect(type="update", resource="fs.file", count="1")],
    )
    with LedgerStore() as ledger:
        proxy = BelayProxyServer(
            upstream,  # type: ignore[arg-type]
            ContractSet(contracts={contract.tool: contract}, set_hash="sha256:strict"),
            ledger,
            "s_test",
        )
        proxy.lifecycle.start_session("agent")
        async with create_connected_server_and_client_session(proxy.mcp_server) as client:
            await client.list_tools()
            pending = await client.call_tool(contract.tool, {})
            assert pending.structuredContent is not None
            assert pending.structuredContent["status"] == "pending_approval"
            assert upstream.calls == []

            assert proxy.lifecycle.approval_stage is not None
            proxy.lifecycle.approval_stage.queue.approve(
                pending.structuredContent["approval_id"], approved_by="operator"
            )
            approved = await client.call_tool(contract.tool, {})
            assert approved.structuredContent == {"written": 1}
            assert upstream.calls == [(contract.tool, {})]



@pytest.mark.parametrize("with_idempotency", [False, True])
async def test_upstream_mcp_error_stays_an_error_and_is_not_committed(
    with_idempotency: bool,
) -> None:
    """@spec("8.1") — an explicit tool error is recorded as a failed saga step."""
    from belay.contracts.model import Contract, Effect
    from belay.policy.model import PolicyDoc, ToolRule
    from belay.rewind.service import RewindService

    tool_error = CallToolResult(
        content=[TextContent(type="text", text="Validation failed")],
        structuredContent={"kind": "validation"},
        isError=True,
    )

    class RejectingUpstream(FakeUpstream):
        async def call_tool(self, tool: str, args: dict[str, Any]) -> CallToolResult:
            self.calls.append((tool, args))
            return tool_error

    upstream = RejectingUpstream()
    contract = Contract(
        belay_contract="0.1",
        tool="fs.write_file",
        reversibility="irreversible",
        idempotency_key="$args.request_id" if with_idempotency else None,
        effects=[Effect(type="update", resource="fs.file", count="1")],
    )
    policy = PolicyDoc(tools=[ToolRule(match=contract.tool, verdict="allow")])
    with LedgerStore() as ledger:
        proxy = BelayProxyServer(
            upstream,  # type: ignore[arg-type]
            ContractSet(contracts={contract.tool: contract}, set_hash="sha256:error"),
            ledger,
            "s_test",
            policy=policy,
        )
        proxy.lifecycle.start_session("agent")

        async with create_connected_server_and_client_session(proxy.mcp_server) as client:
            for _ in range(2 if with_idempotency else 1):
                result = await client.call_tool(contract.tool, {"request_id": "row-1"})
                assert result.isError
                assert result.content == tool_error.content
                assert result.structuredContent == tool_error.structuredContent

        events = ledger.read("s_test")
        assert upstream.calls == [(contract.tool, {"request_id": "row-1"})]
        assert all(e.type not in {"step_committed", "compensation_registered"} for e in events)
        assert any(e.type == "step_failed" for e in events)
        assert all(
            e.payload["result"]["isError"] for e in events if e.type == "result_recorded"
        )
        assert RewindService(ledger=ledger).build_plan("s_test").steps == []

