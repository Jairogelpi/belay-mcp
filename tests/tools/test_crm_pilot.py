"""Exercise the installed CRM pilot entry point with the real stdio proxy."""

import json
from pathlib import Path

import pytest
from conformance.cli import app
from typer.testing import CliRunner


@pytest.mark.slow
def test_crm_pilot_runs_without_chronomcp_or_node(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    result = CliRunner().invoke(app, ["crm-pilot", "--out", str(report)])

    assert result.exit_code == 0, result.output
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["chronomcp_commit"] is None
    assert data["environment"]["node"] is None
    assert len(data["runs"]) == 5
    assert all(row["chain_valid"] and row["trusted_signature_valid"] for row in data["runs"])
    assert (
        next(row for row in data["runs"] if row["case"] == "clean_recovery")["recovery_status"]
        == "restored"
    )
