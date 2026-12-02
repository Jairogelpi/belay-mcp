"""`belay wrap` config: which upstream server to run and which contracts govern it.

Written by `belay wrap` for one server, or configured with named upstreams
for one shared gateway. Read by `belay run` and recovery commands.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, model_validator

from belay.canonical import canonical_hash
from belay.contracts.loader import build_contract_set, load_contract_set
from belay.contracts.model import Contract, ContractSet
from belay.errors import BelayError

_UPSTREAM_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def qualified_tool(namespace: str, tool: str) -> str:
    return f"{namespace}__{tool}"


class UpstreamCommand(BaseModel):
    """How to launch the wrapped MCP server as a stdio subprocess."""

    model_config = ConfigDict(extra="forbid")

    command: str
    args: list[str] = []


class NamedUpstream(UpstreamCommand):
    """A server's own contracts and stdio launch settings."""

    contracts: list[str]
    unsafe_passthrough: list[str] = []
    cwd: str | None = None


class WrapConfig(BaseModel):
    """Persisted result of `belay wrap` (spec §4.6, §4.7; plan.md E3)."""

    model_config = ConfigDict(extra="forbid")

    belay_wrap: str = "0.1"
    upstream: UpstreamCommand | None = None
    upstreams: dict[str, NamedUpstream] = {}
    contracts: list[str] = []
    unsafe_passthrough: list[str] = []
    db: str = "belay.db"
    # E14 (plan-v2): default identity for sessions of this wrapped server;
    # `belay run --initiated-by`/`--on-behalf-of` override it per-run.
    initiated_by: str = "unknown"
    on_behalf_of: str | None = None

    @model_validator(mode="after")
    def _validate_layout(self) -> WrapConfig:
        if self.upstream is not None:
            if self.upstreams or "contracts" not in self.model_fields_set:
                raise ValueError("use upstream with contracts, or use named upstreams")
        else:
            if not self.upstreams or {"contracts", "unsafe_passthrough"} & self.model_fields_set:
                raise ValueError("named upstreams must declare contracts and overrides per server")
            for name in self.upstreams:
                if not _UPSTREAM_NAME.fullmatch(name):
                    raise ValueError(f"invalid upstream name: {name!r}")
        return self

    def load_contracts(self) -> ContractSet:
        if not self.upstreams:
            return load_contract_set(self.contracts)
        contracts: dict[str, Contract] = {}
        for namespace, upstream in self.upstreams.items():
            for contract in load_contract_set(upstream.contracts).contracts.values():
                qualified = _qualify_contract(namespace, contract)
                contracts[qualified.tool] = qualified
        return build_contract_set(contracts)

    def passthrough_tools(self) -> frozenset[str]:
        if not self.upstreams:
            return frozenset(self.unsafe_passthrough)
        return frozenset(
            qualified_tool(namespace, tool)
            for namespace, upstream in self.upstreams.items()
            for tool in upstream.unsafe_passthrough
        )

    def routing_hash(self) -> str | None:
        if not self.upstreams:
            return None
        return canonical_hash(
            {
                name: {
                    "command": upstream.command,
                    "args": upstream.args,
                    "cwd": upstream.cwd,
                    "unsafe_passthrough": sorted(set(upstream.unsafe_passthrough)),
                }
                for name, upstream in self.upstreams.items()
            }
        )

    def save(self, path: str | Path) -> None:
        exclude = (
            {"upstream", "contracts", "unsafe_passthrough"} if self.upstreams else {"upstreams"}
        )
        text = self.model_dump_json(indent=2, exclude=exclude)
        Path(path).write_text(text + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> WrapConfig:
        path = Path(path).resolve()
        config = cls.model_validate_json(path.read_text(encoding="utf-8"))
        if config.upstreams:
            config.db = str((path.parent / config.db).resolve())
            for upstream in config.upstreams.values():
                upstream.cwd = str((path.parent / (upstream.cwd or ".")).resolve())
                upstream.contracts = [
                    str((path.parent / contract).resolve()) for contract in upstream.contracts
                ]
        return config


def _qualify_contract(namespace: str, contract: Contract) -> Contract:
    undo = contract.undo
    capture = contract.capture
    verification = contract.verification
    if verification is not None:
        target = verification.get("tool")
        if not isinstance(target, str) or not target:
            raise BelayError(
                "contract_invalid", {"tool": contract.tool, "field": "verification.tool"}
            )
        verification = {**verification, "tool": qualified_tool(namespace, target)}
    return contract.model_copy(
        update={
            "tool": qualified_tool(namespace, contract.tool),
            "undo": (
                undo.model_copy(update={"tool": qualified_tool(namespace, undo.tool)})
                if undo is not None else None
            ),
            "capture": (
                capture.model_copy(update={"tool": qualified_tool(namespace, capture.tool)})
                if capture is not None else None
            ),
            "verification": verification,
        }
    )
