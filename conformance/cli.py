"""`belay-conformance` console script (plan.md E8, spec §13).

belay-conformance run --target belay --level 3
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Annotated

import pytest
import typer

from conformance.report import ConformanceReport, markers_for_level

app = typer.Typer(
    name="belay-conformance",
    help="Run the Belay public conformance suite against a ConformanceTarget.",
    no_args_is_help=True,
)

_TESTS_DIR = Path(__file__).resolve().parent / "tests"
_CRM_PILOT = _TESTS_DIR.parents[1] / "examples" / "crm-recovery-benchmark" / "compare.py"


@app.command()
def run(
    target: str = typer.Option("belay", help="'belay' or a 'module:ClassName' adapter path."),
    level: int = typer.Option(3, min=1, max=3, help="Conformance level to report (spec §13)."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the L1..`level` scenarios against `--target` and print a report."""
    markers = " or ".join(markers_for_level(level))
    args = [
        str(_TESTS_DIR),
        "-m",
        markers,
        f"--conformance-target={target}",
        "-p",
        "no:cacheprovider",
        "--override-ini=addopts=",
    ]
    if verbose:
        args.append("-v")
    exit_code = pytest.main(args)

    report = ConformanceReport(target=target, level=level, exit_code=int(exit_code))
    typer.echo(report.render())
    raise typer.Exit(code=0 if report.passed else 1)


@app.command()
def crm_pilot(
    out: Annotated[Path, typer.Option(help="Write the pilot report here.")] = Path(
        "belay-crm-pilot.json"
    ),
    odoo_config: Annotated[
        Path | None, typer.Option(help="Use a disposable Odoo lab instead of SQLite.")
    ] = None,
) -> None:
    """Run the CRM recovery pilot with synthetic contacts and signed evidence checks."""
    args = [
        sys.executable,
        str(_CRM_PILOT),
        "--pilot",
        "--strict-output",
        "--runs",
        "1",
        "--out",
        str(out),
    ]
    if odoo_config is not None:
        args.extend(["--odoo-config", str(odoo_config)])
    result = subprocess.run(args, check=False)
    if result.returncode:
        raise typer.Exit(code=result.returncode)
    typer.echo(f"CRM pilot report written to {out}")


@app.command()
def version() -> None:
    """Print the conformance suite's spec version (spec §13/§14)."""
    typer.echo("belay-conformance: spec 0.1")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
