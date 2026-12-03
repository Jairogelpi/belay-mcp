"""Disposable SQLite CRM exposed through a real MCP stdio server."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TypedDict

from crm_state import OdooContacts, SQLiteContacts, database
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


class UpdatedContact(TypedDict):
    previous_email: str


def compensation(tool: str, **mapping: str) -> dict:
    return {
        "dev.chronomcp/compensate": {
            "reversibility": "compensable",
            "compensation": {"toolName": tool, "parameterMapping": mapping, "maxRetries": 0},
        }
    }


def server(
    path: Path, contacts: SQLiteContacts | OdooContacts, *, wrong_restore: bool, strict_output: bool
) -> FastMCP:
    mcp = FastMCP("disposable-crm")
    read_only = ToolAnnotations(readOnlyHint=True)

    @mcp.tool(annotations=read_only)
    def get_contact(contact_id: str) -> dict[str, Any]:
        """Read the current contact email, or null when the row is absent."""
        return {"email": contacts.get(contact_id)}

    @mcp.tool(annotations=read_only)
    def verify_contact(contact_id: str, expected_email: str | None) -> dict[str, Any]:
        """Read back an email and check the intended postcondition."""
        current = get_contact(contact_id)
        if current["email"] != expected_email:
            raise ValueError("The restored contact does not match the pre-import state")
        return current

    def update_contact_email(contact_id: str, email: str) -> UpdatedContact:
        """Replace an existing contact's email and return its previous value."""
        return {"previous_email": contacts.update(contact_id, email)}

    def update_with_open_schema(contact_id: str, email: str) -> dict[str, Any]:
        """Replace an existing contact's email and return its previous value."""
        return dict(update_contact_email(contact_id, email))

    mcp.add_tool(
        update_contact_email if strict_output else update_with_open_schema,
        name="update_contact_email",
        meta=compensation(
            "restore_contact_email",
            contact_id="$.input.contact_id",
            expected_email="$.input.email",
            previous_email="$.output.structuredContent.previous_email",
        ),
    )

    @mcp.tool(
        meta=compensation(
            "remove_imported_contact",
            contact_id="$.input.contact_id",
            expected_email="$.input.email",
            expected_version="$.output.structuredContent.version",
        )
    )
    def create_contact(contact_id: str, email: str) -> dict[str, Any]:
        """Insert a new contact without replacing an existing row."""
        return {"contact_id": contact_id, "version": contacts.create(contact_id, email)}

    @mcp.tool()
    def restore_contact_email(
        contact_id: str, expected_email: str, previous_email: str
    ) -> dict[str, Any]:
        """Restore an email if it still has the value written by the import."""
        if wrong_restore:
            return {"ok": True}
        contacts.restore(contact_id, expected_email, previous_email)
        return {"ok": True}

    @mcp.tool()
    def remove_imported_contact(
        contact_id: str, expected_email: str, expected_version: str | None = None
    ) -> dict[str, Any]:
        """Remove an untouched contact created by this import."""
        contacts.remove(contact_id, expected_email, expected_version)
        return {"ok": True}

    @mcp.tool(meta={"dev.chronomcp/compensate": {"reversibility": "irreversible"}})
    def send_notice(contact_id: str) -> dict[str, Any]:
        """Record a simulated external notification in the append-only outbox."""
        with database(path) as connection:
            connection.execute("INSERT INTO outbox VALUES (?, ?)", (contact_id, "imported"))
        return {"sent": True}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False))
    def reject_import_line() -> dict[str, Any]:
        """Simulate a business constraint violation before writing anything."""
        contacts.reject_import_line()
        raise AssertionError("The invalid import line unexpectedly returned success")

    return mcp


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("--wrong-restore", action="store_true")
    parser.add_argument("--strict-output", action="store_true")
    parser.add_argument("--odoo-config", type=Path)
    parser.add_argument("--namespace")
    args = parser.parse_args()
    contacts = (
        OdooContacts(json.loads(args.odoo_config.read_text()), args.namespace, actor="integration")
        if args.odoo_config is not None
        else SQLiteContacts(args.db)
    )
    server(
        args.db, contacts, wrong_restore=args.wrong_restore, strict_output=args.strict_output
    ).run()
