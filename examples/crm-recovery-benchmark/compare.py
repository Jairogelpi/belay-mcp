"""Compare Belay and ChronoMCP on the same disposable CRM over MCP stdio."""

from __future__ import annotations

import argparse
import json
import math
import platform
import statistics
import subprocess
import sys
import tempfile
import uuid
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any

import anyio
from belay.ledger.store import LedgerStore
from crm_state import (
    EXTERNAL_EMAIL,
    IMPORT_EMAIL,
    NEW_EMAIL,
    ORIGINAL_EMAIL,
    OdooContacts,
    SQLiteContacts,
    init_state,
    snapshot,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

HERE = Path(__file__).resolve().parent
BELAY_REPO = HERE.parents[1]
BELAY = [sys.executable, "-m", "belay.cli.main"]
CASES = ("rejected", "clean_recovery", "irreversible_notice", "concurrent_edit", "wrong_restore")
POLICY = {
    "belay_policy": "0.1",
    "tools": [
        {"match": name, "verdict": "pause"}
        for name in ("update_contact_email", "create_contact", "send_notice", "reject_import_line")
    ]
    + [
        {"match": name, "verdict": "allow"}
        for name in ("restore_contact_email", "remove_imported_contact")
    ],
}


def command(argv: list[str], cwd: Path, *, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=30, check=check)


def revision(repo: Path) -> str:
    return command(["git", "rev-parse", "HEAD"], repo).stdout.strip()


async def guarded_call(
    client: ClientSession,
    product: str,
    work: Path,
    db_path: Path,
    calls: list[dict[str, Any]],
    tool: str,
    args: dict[str, Any],
    *,
    reject: bool = False,
) -> CallToolResult:
    started = perf_counter()
    result = await client.call_tool(tool, args)
    reply = result.structuredContent or {}
    if product == "belay":
        if reply.get("status") != "pending_approval":
            raise AssertionError(f"Belay did not require approval for {tool}: {result}")
        approval = reply["approval_id"]
        decision = "reject" if reject else "approve"
        command(
            [*BELAY, "approvals", decision, approval, "--db", str(db_path), "--by", "operator"],
            work,
        )
        result = await client.call_tool(tool, args)
    calls.append({"tool": tool, "tool_error": result.isError, "ms": elapsed_ms(started)})
    return result


def elapsed_ms(started: float) -> float:
    return round((perf_counter() - started) * 1000, 3)


def belay_audit(work: Path, config: Path, ledger: Path, recover: bool) -> dict:
    with LedgerStore(f"sqlite:///{ledger.as_posix()}") as store:
        initial = store.read_all()
        session_id = next(event.session_id for event in initial if event.type == "session_started")
        recovery_ms = None
        if recover:
            started = perf_counter()
            command(
                [
                    *BELAY,
                    "rewind",
                    session_id,
                    "--config",
                    str(config),
                    "--policy",
                    str(work / "policy.json"),
                    "--by",
                    "operator",
                ],
                work,
                check=False,  # partial recovery is a supported CLI outcome with exit 1
            )
            recovery_ms = elapsed_ms(started)
        events = store.read(session_id)
    chain = command([*BELAY, "verify", str(ledger)], work)
    key, evidence = work / "signing.key", work / "evidence.json"
    command([*BELAY, "keygen", str(key)], work)
    command(
        [
            *BELAY,
            "verify-export",
            session_id,
            "--db",
            str(ledger),
            "--key",
            str(key),
            "--out",
            str(evidence),
        ],
        work,
    )
    verifier = work / "independent-verifier"
    verifier.mkdir()
    public_copy, evidence_copy = verifier / "operator.pub", verifier / "evidence.json"
    public_copy.write_bytes(key.with_suffix(".key.pub").read_bytes())
    evidence_copy.write_bytes(evidence.read_bytes())
    signature = command(
        [*BELAY, "verify-evidence", str(evidence_copy), "--pubkey", str(public_copy)], verifier
    )

    tools = {e.step_seq: e.payload["tool"] for e in events if e.type == "step_journaled"}
    recovery = next((e.payload for e in events if e.type == "rewind_completed"), {})
    outcomes = {
        tools[step]: category
        for category in ("compensated", "restored", "skipped", "failed", "paused")
        for step in recovery.get(category, [])
    }
    failure = next(
        (
            e
            for e in initial
            if e.type == "step_journaled" and e.payload["tool"] == "reject_import_line"
        ),
        None,
    )
    return {
        "chain_valid": "chain: OK" in chain.stdout and "coherence: OK" in chain.stdout,
        "trusted_signature_valid": "evidence: VALID" in signature.stdout,
        "approval_requests": sum(e.type == "approval_requested" for e in events),
        "outcomes": outcomes,
        "recovery_status": recovery.get("verified_result"),
        "failed_forward_step_committed": failure is not None
        and any(e.step_seq == failure.step_seq and e.type == "step_committed" for e in initial),
        "recovery_ms": recovery_ms,
    }


def chrono_audit(work: Path, chrono: list[str], audit_path: Path, recovered: bool) -> dict:
    chain = command([*chrono, "verify", str(audit_path)], work)
    events = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    outcomes = {
        e["data"]["toolName"]: e["data"]["status"] for e in events if e["event"] == "rollback_step"
    }
    return {
        "chain_valid": chain.returncode == 0,
        "trusted_signature_valid": None,  # CLI verifies the SHA-256 chain
        "approval_requests": sum(
            e["data"].get("decision") in {"approved", "denied"}
            for e in events
            if e["event"] == "tool_call_decision"
        ),
        "outcomes": outcomes,
        "recovery_status": "automatic" if recovered else None,
        "failed_forward_step_committed": any(
            e["data"].get("tool") == "reject_import_line" and e["data"].get("ok") is True
            for e in events
            if e["event"] == "tool_call_result"
        ),
        "recovery_ms": None,  # the failed MCP call includes the automatic rollback
    }


async def run_case(
    work: Path,
    product: str,
    case: str,
    chrono: list[str],
    *,
    strict_output: bool,
    odoo_config: dict[str, str] | None,
) -> dict:
    work.mkdir(parents=True)
    state_path, ledger = work / "crm.sqlite", work / "belay.sqlite"
    config, chrono_log = work / "wrap.json", work / "chrono.jsonl"
    deny = case == "rejected"
    init_state(state_path)
    upstream = [sys.executable, str(HERE / "crm_server.py"), str(state_path)]
    observer: SQLiteContacts | OdooContacts
    if odoo_config is None:
        observer = SQLiteContacts(state_path)
    else:
        namespace = f"BELAYBENCH-{uuid.uuid4().hex}-"
        observer = OdooContacts(odoo_config, namespace, actor="operator")
        integration_config = work / "integration.json"
        with integration_config.open("x", encoding="utf-8") as file:
            integration_config.chmod(0o600)
            json.dump(
                {key: odoo_config[key] for key in ("base_url", "database", "integration")},
                file,
            )
        upstream.extend(["--odoo-config", str(integration_config), "--namespace", namespace])
    observer.create("C100", ORIGINAL_EMAIL)
    before = snapshot(state_path, observer)
    if case == "wrong_restore":
        upstream.append("--wrong-restore")
    if strict_output:
        upstream.append("--strict-output")
    if product == "belay":
        (work / "policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
        command(
            [
                *BELAY,
                "wrap",
                str(HERE),
                "--contracts",
                str(HERE / "contracts.yaml"),
                "--command",
                upstream[0],
                *(f"--arg={arg}" for arg in upstream[1:]),
                "--db",
                str(ledger),
                "--out",
                str(config),
            ],
            work,
        )
        proxy = [
            *BELAY,
            "run",
            "--config",
            str(config),
            "--policy",
            str(work / "policy.json"),
            "--initiated-by",
            "agent",
        ]
    else:
        proxy = [
            sys.executable,
            str(HERE / "tty_operator.py"),
            "n" if deny else "y",
            *chrono,
            "guard",
            "--mode",
            "gate",
            "--saga",
            "--audit",
            str(chrono_log),
            "--",
            *upstream,
        ]

    params = StdioServerParameters(command=proxy[0], args=proxy[1:], cwd=work)
    calls: list[dict[str, Any]] = []
    with (work / "stderr.txt").open("w", encoding="utf-8") as errors, anyio.fail_after(30):
        async with stdio_client(params, errlog=errors) as io, ClientSession(*io) as client:
            await client.initialize()
            await client.list_tools()
            first = await guarded_call(
                client,
                product,
                work,
                ledger,
                calls,
                "update_contact_email",
                {"contact_id": "C100", "email": IMPORT_EMAIL},
                reject=deny,
            )
            if first.isError != deny:
                raise AssertionError(f"Unexpected approval result: {first}")
            if not deny:
                if case == "irreversible_notice":
                    sent = await guarded_call(
                        client, product, work, ledger, calls, "send_notice", {"contact_id": "C100"}
                    )
                    assert not sent.isError, sent
                created = await guarded_call(
                    client,
                    product,
                    work,
                    ledger,
                    calls,
                    "create_contact",
                    {"contact_id": "C200", "email": NEW_EMAIL},
                )
                assert not created.isError, created
                if case == "concurrent_edit":
                    observer.update("C100", EXTERNAL_EMAIL)
                edited_email = EXTERNAL_EMAIL if case == "concurrent_edit" else IMPORT_EMAIL
                assert snapshot(state_path, observer)["contacts"] == {
                    "C100": edited_email,
                    "C200": NEW_EMAIL,
                }
                failed = await guarded_call(
                    client, product, work, ledger, calls, "reject_import_line", {}
                )
                assert failed.isError, failed
                if odoo_config is not None:
                    assert any(
                        content.type == "text" and "Odoo rejected the request" in content.text
                        for content in failed.content
                    ), failed

    audit = (
        belay_audit(work, config, ledger, not deny)
        if product == "belay"
        else chrono_audit(work, chrono, chrono_log, not deny)
    )
    after = snapshot(state_path, observer)
    expected_email = {
        "wrong_restore": IMPORT_EMAIL,
        "concurrent_edit": EXTERNAL_EMAIL,
    }.get(case, ORIGINAL_EMAIL)
    expected = {
        "contacts": {"C100": expected_email},
        "outbox": [["C100", "imported"]] if case == "irreversible_notice" else [],
    }
    if after != expected:
        raise AssertionError(
            f"Unexpected CRM state in {product}/{case}: {after}, wanted {expected}"
        )
    if not audit["chain_valid"] or audit["approval_requests"] != len(calls):
        raise AssertionError(f"Unexpected audit outcome in {product}/{case}: {audit}")
    update_outcome = audit["outcomes"].get("update_contact_email")
    false_success = case in {"wrong_restore", "concurrent_edit"} and update_outcome in {
        "compensated",
        "restored",
    }
    return {
        "product": product,
        "case": case,
        "before": before,
        "after": after,
        "calls": calls,
        "false_recovery_success": false_success,
        **audit,
    }


def timing_stats(rows: list[dict]) -> dict:
    durations = sorted(
        call["ms"] for row in rows for call in row["calls"] if not call["tool_error"]
    )
    return {
        "samples": len(durations),
        "p50": statistics.median(durations),
        "p95": durations[math.ceil(0.95 * len(durations)) - 1],
    }


async def compare(args: argparse.Namespace) -> None:
    chrono = []
    products = ("belay",)
    if args.chronomcp is not None:
        chrono = ["node", str(args.chronomcp / "packages/proxy/dist/cli.js")]
        if not Path(chrono[1]).is_file():
            raise ValueError(f"Build ChronoMCP before running the benchmark: {chrono[1]}")
        products += ("chronomcp",)
    odoo_config = (
        json.loads(args.odoo_config.read_text(encoding="utf-8"))
        if args.odoo_config is not None
        else None
    )
    rows = []
    with tempfile.TemporaryDirectory(prefix="belay-crm-benchmark-") as temp:
        for repeat in range(1, args.runs + 1):
            for case in CASES:
                for product in products:
                    print(f"Run {repeat}: {product}/{case}", file=sys.stderr, flush=True)
                    row = await run_case(
                        Path(temp) / f"{repeat}-{product}-{case}",
                        product,
                        case,
                        chrono,
                        strict_output=args.strict_output,
                        odoo_config=odoo_config,
                    )
                    rows.append({"run": repeat, **row})
    summary = {
        product: timing_stats([row for row in rows if row["product"] == product])
        for product in products
    }
    result = {
        "belay_commit": revision(BELAY_REPO) if (BELAY_REPO / ".git").exists() else None,
        "belay_version": version("belay-mcp"),
        "chronomcp_commit": revision(args.chronomcp) if chrono else None,
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "node": command(["node", "--version"], HERE).stdout.strip() if chrono else None,
        },
        "runs_per_case": args.runs,
        "strict_output": args.strict_output,
        "backend": "odoo-json2" if odoo_config is not None else "sqlite",
        "odoo": (
            {key: odoo_config.get(key) for key in ("odoo_commit", "postgres_version")}
            if odoo_config is not None
            else None
        ),
        "successful_gated_call_ms": summary,
        "runs": rows,
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--chronomcp", type=Path, help="Built ChronoMCP checkout")
    mode.add_argument("--pilot", action="store_true", help="Run the Belay-only pilot")
    parser.add_argument("--out", type=Path, required=True, help="JSON output file")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--strict-output", action="store_true", help="Use a strict update output")
    parser.add_argument("--odoo-config", type=Path, help="Local disposable Odoo JSON-2 lab config")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.chronomcp is not None:
        args.chronomcp = args.chronomcp.resolve()
    anyio.run(compare, args)
