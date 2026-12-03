# CRM recovery benchmark

Compare Belay and ChronoMCP through their actual MCP stdio proxies, approval interfaces and recovery commands. Each run starts with a fresh contact scope. An observer reads the business state directly before and after the proxy acts. Use the SQLite backend for a portable run or a disposable Odoo 19 Community database for the JSON-2 integration.

## Scenarios

| Scenario | Expected contacts after recovery | Expected residue |
| --- | --- | --- |
| Rejected change | Original email, no new row | None |
| Third import row fails | Original email, new row removed | None |
| Notice sent before failure | Original email, new row removed | One entry in the simulated external outbox |
| Operator edits before recovery | Operator's email, new row removed | The import cannot undo the intervening edit |
| Restore tool returns success without writing | Imported email, new row removed | The email remains unrestored and should be reported as such |

Belay uses its standard approval queue and explicit `rewind`. ChronoMCP uses `--mode gate --saga` with its local terminal prompt. The harness answers as a scripted operator in each product. The same MCP server provides each product with its supported compensation declaration. Belay captures the prior value and uses a verification tool on rewind. ChronoMCP maps the same prior value from the forward result. Both use the same underlying inverse operations.

The `false_recovery_success` field records a compensation acknowledgment that the independent state check could not confirm. For ChronoMCP the `compensated` status is an acknowledgment from the inverse call. The benchmark separately records the observed contact state. The concurrent edit occurs before the inverse is invoked. SQLite uses a conditional update for that inverse. The Odoo adapter checks and writes through separate JSON-2 requests, so this scenario does not establish atomicity for writes that race the check itself.

## Run

Python 3.12 or newer, Node and a POSIX terminal are needed. Build the [ChronoMCP revision used in the measurements](https://github.com/chronomcp/chronomcp/tree/10803b54702a1a26805f45d713fc86c37c75484b) in a separate checkout.

```sh
npm --prefix /path/to/chronomcp install --ignore-scripts
npm --prefix /path/to/chronomcp/packages/proxy run build
python -m pip install -e '.[dev]'
python examples/crm-recovery-benchmark/compare.py \
  --chronomcp /path/to/chronomcp --runs 3 --out /tmp/benchmark.json
```

Use `--strict-output` to require the MCP SDK to validate the update response against a structured schema with a required `previous_email` field. The benchmark commits neither benchmark credentials nor signing keys.

### Odoo 19 Community

Initialize a fresh PostgreSQL-backed Odoo database named `belay_crm_benchmark` with `crm,contacts,rpc`, demo data disabled, and HTTP bound to loopback. Provision the benchmark accounts once from the Odoo shell, using the same database configuration that the server uses.

```sh
export BELAY_BENCH_ODOO_CONFIG=/tmp/belay-bench-odoo.json
export BELAY_BENCH_ODOO_COMMIT="$(git -C /path/to/odoo rev-parse HEAD)"
export BELAY_BENCH_ODOO_URL=http://127.0.0.1:18069
odoo-bin shell -d belay_crm_benchmark --no-http \
  < examples/crm-recovery-benchmark/bootstrap_odoo.py
python examples/crm-recovery-benchmark/compare.py \
  --chronomcp /path/to/chronomcp --runs 3 --strict-output \
  --odoo-config /tmp/belay-bench-odoo.json --out /tmp/benchmark-odoo.json
```

The Odoo adapter mutates `res.partner` via JSON-2, using per-run synthetic references. Its observer uses a separate Odoo user for fixture setup, the intervening edit and the independent reads. The failure is an actual Odoo `create` rejected by the constraint requiring contacts to have a name. The notice lives in a SQLite outbox and sends no email. The benchmark assesses the selected business fields rather than Odoo timestamps, history or linked records. Use a disposable database because the final state is retained as test evidence until the environment is discarded.

## Interpret the numbers

The timing samples cover successful gated tool calls. For Belay they include starting the approval CLI and retrying through MCP. For ChronoMCP they include the automated terminal answer in its running proxy. They exclude human decision time, setup and recovery. A failed ChronoMCP call returns after its automatic compensation. Belay's operator-initiated recovery has a separate duration. These measurements describe the default workflows in this harness, not relative proxy overhead or production throughput.

## Recorded Odoo run

[Raw measurements](results-odoo19.json) contain three repeats per product and scenario,
including the observed contacts, outbox, calls and each product's recovery report.
The Belay measurement was recorded from a local commit with the same production
files as [PR #10](https://github.com/Jairogelpi/belay-mcp/pull/10).
