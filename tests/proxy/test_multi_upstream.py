from __future__ import annotations

import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import yaml
from belay.ledger.store import LedgerStore
from belay.ledger.verify import verify_chain, verify_coherence
from belay.proxy.config import WrapConfig
from belay.proxy.upstream import connect_upstreams
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_CLI = [sys.executable, "-m", "belay.cli.main"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def fs_service(root: Path, contracts: str) -> dict:
    return {
        "command": sys.executable,
        "args": [
            "-c",
            "import os,runpy,sys; os.environ['BELAY_FS_ROOT']=sys.argv[1]; "
            "runpy.run_path(sys.argv[2], run_name='__main__')",
            str(root),
            str(REPO_ROOT / "examples/fs-server/server.py"),
        ],
        "contracts": [contracts],
    }


@pytest.mark.parametrize(
    "fields",
    [
        {"upstreams": {}},
        {"upstreams": {"a__b": {"command": "tool", "contracts": []}}},
        {"upstream": {"command": "tool"}},
        {
            "upstream": {"command": "tool"},
            "contracts": [],
            "upstreams": {"files": {"command": "tool", "contracts": []}},
        },
        {
            "contracts": ["ambiguous.yaml"],
            "upstreams": {"files": {"command": "tool", "contracts": []}},
        },
    ],
)
def test_rejects_empty_or_ambiguous_routes(fields: dict) -> None:
    with pytest.raises(ValidationError):
        WrapConfig.model_validate(fields)


def test_gateway_config_qualifies_contract_references_and_overrides(tmp_path: Path) -> None:
    contracts = REPO_ROOT / "examples/contracts/fs.yaml"
    config = WrapConfig.model_validate(
        {
            "upstreams": {
                name: {"command": name, "contracts": [str(contracts)]}
                for name in ("left", "right")
            },
        }
    )
    config.upstreams["right"].unsafe_passthrough.append("uncontracted")
    config_file = tmp_path / "workspace.json"
    config.save(config_file)
    loaded = WrapConfig.load(config_file)
    assert loaded.upstream is None
    assert loaded.upstreams["left"].cwd == str(tmp_path)
    assert loaded.passthrough_tools() == {"right__uncontracted"}
    assert loaded.routing_hash()
    before = loaded.load_contracts()
    right = before.resolve("right__fs.write_file")
    assert right is not None
    assert right.capture and right.capture.tool == "right__fs.read_file"
    assert right.undo and right.undo.tool == "right__fs.write_file"
    assert right.verification and right.verification["tool"] == "right__fs.read_file"
    assert before.resolve("fs.write_file") is None
    loaded.upstreams = dict(reversed(list(loaded.upstreams.items())))
    assert loaded.load_contracts().set_hash == before.set_hash
    assert loaded.routing_hash() == WrapConfig.load(config_file).routing_hash()


@pytest.mark.anyio
async def test_gateway_closes_first_upstream_if_second_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = WrapConfig.model_validate(
        {
            "upstreams": {
                name: {"command": name, "contracts": []} for name in ("left", "right")
            }
        }
    )
    closed: list[str] = []

    @asynccontextmanager
    async def connect(command, args, *, env, cwd):
        if command == "right":
            raise RuntimeError("unavailable")
        try:
            yield None
        finally:
            closed.append(command)

    monkeypatch.setattr("belay.proxy.upstream.connect_stdio", connect)
    with pytest.raises(RuntimeError, match="unavailable"):
        async with connect_upstreams(config):
            pytest.fail("the gateway opened without all required servers")
    assert closed == ["left"]


@pytest.mark.slow
@pytest.mark.anyio
async def test_cli_routes_tools_and_rewinds_one_ledger(tmp_path: Path) -> None:
    left = tmp_path / "left"
    right = tmp_path / "right"
    for root in (left, right):
        root.mkdir()
        (root / "memo.txt").write_text(f"original {root.name}", encoding="utf-8")
    contracts = (REPO_ROOT / "examples/contracts/fs.yaml").read_text(encoding="utf-8")
    (tmp_path / "left.yaml").write_text(contracts, encoding="utf-8")
    (tmp_path / "right.yaml").write_text(
        yaml.safe_dump_all(
            doc for doc in yaml.safe_load_all(contracts) if doc["tool"] != "fs.delete_file"
        ),
        encoding="utf-8",
    )
    config_path = tmp_path / "gateway.json"
    config = {
        "db": "ledger.db",
        "upstreams": {
            "left": fs_service(left, "left.yaml"),
            "right": fs_service(right, "right.yaml"),
        },
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    params = StdioServerParameters(
        command=BASE_CLI[0], args=[*BASE_CLI[1:], "run", "-c", str(config_path)],
        cwd=str(REPO_ROOT),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert {"left__fs.write_file", "right__fs.write_file"} <= names
        assert "fs.write_file" not in names
        for namespace in ("left", "right"):
            result = await session.call_tool(
                f"{namespace}__fs.write_file", {"path": "memo.txt", "content": f"new {namespace}"}
            )
            assert not result.isError, result.content
        refused = await session.call_tool("right__fs.delete_file", {"path": "memo.txt"})
        assert refused.isError
        assert "contract_missing" in refused.content[0].text

    assert (left / "memo.txt").read_text() == "new left"
    assert (right / "memo.txt").read_text() == "new right"
    with LedgerStore(f"sqlite:///{tmp_path / 'ledger.db'}") as ledger:
        events = ledger.read_all()
    session_id = events[0].session_id
    assert {event.session_id for event in events} == {session_id}
    assert len({event.step_seq for event in events if event.type == "step_committed"}) == 2
    assert events[0].payload["routing_hash"]
    assert verify_chain(events).ok
    assert verify_coherence(events).ok

    swapped = tmp_path / "swapped.json"
    config["upstreams"]["right"]["args"][2] = str(left)
    swapped.write_text(json.dumps(config), encoding="utf-8")
    wrong_rewind = await anyio.to_thread.run_sync(
        lambda: subprocess.run(
            [*BASE_CLI, "rewind", session_id, "-c", str(swapped)], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=30,
        )
    )
    assert wrong_rewind.returncode != 0
    assert "routing or contracts differ" in wrong_rewind.stderr
    assert (right / "memo.txt").read_text() == "new right"

    rewind = await anyio.to_thread.run_sync(
        lambda: subprocess.run(
            [*BASE_CLI, "rewind", session_id, "-c", str(config_path)], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=30,
        )
    )
    assert rewind.returncode == 0, rewind.stdout + rewind.stderr
    assert "left__fs.write_file -> compensated" in rewind.stdout
    assert "right__fs.write_file -> compensated" in rewind.stdout
    assert (left / "memo.txt").read_text() == "original left"
    assert (right / "memo.txt").read_text() == "original right"
