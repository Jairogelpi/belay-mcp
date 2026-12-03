"""Verify Odoo JSON-2 contact recovery against a committed edit and a held row lock."""

from __future__ import annotations

import argparse
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from crm_state import EXTERNAL_EMAIL, IMPORT_EMAIL, ORIGINAL_EMAIL, OdooContacts, OdooRPCError


def require_conflict(action) -> None:
    try:
        action()
    except OdooRPCError as error:
        if error.kind.endswith("UserError"):
            return
        raise
    raise AssertionError("Odoo accepted an unsafe compensation")


def verify(config: dict, lock_dsn: str | None) -> None:
    namespace = f"BELAYBENCH-{uuid4().hex}-"
    operator = OdooContacts(config, namespace, actor="operator")
    integration = OdooContacts(config, namespace, actor="integration")
    operator.create("RACE", IMPORT_EMAIL)
    lookup = integration._row

    def interleave(contact_id: str) -> dict:
        row = lookup(contact_id)
        assert row is not None
        operator.update(contact_id, EXTERNAL_EMAIL)
        return row

    with patch.object(integration, "_row", side_effect=interleave):
        require_conflict(lambda: integration.restore("RACE", IMPORT_EMAIL, ORIGINAL_EMAIL))
    assert operator.get("RACE") == EXTERNAL_EMAIL
    print("PASS: edit committed between lookup and recovery is preserved")

    version = integration.create("PHONE", IMPORT_EMAIL)
    row = operator._row("PHONE")
    assert row is not None
    operator._rpc("write", ids=[row["id"]], vals={"phone": "555-0102"})
    require_conflict(lambda: integration.remove("PHONE", IMPORT_EMAIL, version))
    assert operator._rpc("read", ids=[row["id"]], fields=["phone"])[0]["phone"] == "555-0102"
    print("PASS: an edit to another field protects an imported contact from deletion")

    if lock_dsn is not None:
        import psycopg2

        operator.create("LOCKED", IMPORT_EMAIL)
        row = operator._row("LOCKED")
        assert row is not None
        with (
            closing(psycopg2.connect(lock_dsn)) as connection,
            connection,
            connection.cursor() as cur,
        ):
            if connection.info.dbname != config["database"]:
                raise ValueError("The lock connection must use the disposable benchmark database")
            cur.execute("SELECT id FROM res_partner WHERE id=%s FOR UPDATE", (row["id"],))
            require_conflict(lambda: integration.restore("LOCKED", IMPORT_EMAIL, ORIGINAL_EMAIL))
        assert operator.get("LOCKED") == IMPORT_EMAIL
        print("PASS: an in-flight row lock makes recovery stop without a write")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--odoo-config", type=Path, required=True)
    parser.add_argument("--lock-dsn", help="Optional libpq DSN for the disposable lab")
    args = parser.parse_args()
    verify(json.loads(args.odoo_config.read_text(encoding="utf-8")), args.lock_dsn)
