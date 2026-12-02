"""Contact storage for the disposable SQLite and Odoo benchmark backends."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ORIGINAL_EMAIL = "before@example.test"
IMPORT_EMAIL = "import@example.test"
NEW_EMAIL = "created@example.test"
EXTERNAL_EMAIL = "operator@example.test"


@contextmanager
def database(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as connection, connection:
        yield connection


def init_state(path: Path) -> None:
    with database(path) as connection:
        connection.executescript(
            "CREATE TABLE contacts (contact_id TEXT PRIMARY KEY, email TEXT NOT NULL);"
            "CREATE TABLE outbox (contact_id TEXT NOT NULL, notice TEXT NOT NULL);"
        )


def snapshot(path: Path, contacts: SQLiteContacts | OdooContacts) -> dict:
    with database(path) as connection:
        return {
            "contacts": contacts.list_emails(),
            "outbox": [
                list(row)
                for row in connection.execute(
                    "SELECT contact_id, notice FROM outbox ORDER BY rowid"
                )
            ],
        }


class SQLiteContacts:
    def __init__(self, path: Path) -> None:
        self.path = path

    def list_emails(self) -> dict[str, str]:
        with database(self.path) as connection:
            return dict(connection.execute("SELECT contact_id, email FROM contacts"))

    def get(self, contact_id: str) -> str | None:
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT email FROM contacts WHERE contact_id = ?", (contact_id,)
            ).fetchone()
        return row[0] if row is not None else None

    def update(self, contact_id: str, email: str) -> str:
        with database(self.path) as connection:
            row = connection.execute(
                "SELECT email FROM contacts WHERE contact_id = ?", (contact_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Contact does not exist")
            connection.execute(
                "UPDATE contacts SET email = ? WHERE contact_id = ?", (email, contact_id)
            )
        return row[0]

    def create(self, contact_id: str, email: str) -> str | None:
        with database(self.path) as connection:
            connection.execute("INSERT INTO contacts VALUES (?, ?)", (contact_id, email))
        return None

    def restore(self, contact_id: str, expected_email: str, previous_email: str) -> None:
        with database(self.path) as connection:
            changed = connection.execute(
                "UPDATE contacts SET email = ? WHERE contact_id = ? AND email = ?",
                (previous_email, contact_id, expected_email),
            ).rowcount
            if changed != 1:
                raise ValueError("Contact changed after import")

    def remove(
        self, contact_id: str, expected_email: str, expected_version: str | None = None
    ) -> None:
        with database(self.path) as connection:
            removed = connection.execute(
                "DELETE FROM contacts WHERE contact_id = ? AND email = ?",
                (contact_id, expected_email),
            ).rowcount
            if removed != 1:
                raise ValueError("Imported contact changed")

    def reject_import_line(self) -> None:
        raise ValueError("Synthetic validation error on the next import row")


class OdooRPCError(RuntimeError):
    def __init__(self, status: int, kind: str) -> None:
        super().__init__(f"Odoo rejected the request (HTTP {status}, {kind})")
        self.kind = kind


class OdooContacts:
    """Use Odoo JSON-2 against a loopback-only disposable benchmark database."""

    def __init__(self, config: dict[str, str], namespace: str, *, actor: str) -> None:
        url = urlsplit(config["base_url"])
        if (
            url.scheme not in {"http", "https"}
            or url.hostname not in {"127.0.0.1", "::1"}
            or url.username is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or config["database"] != "belay_crm_benchmark"
            or not namespace.startswith("BELAYBENCH-")
        ):
            raise ValueError("Odoo benchmark requires the dedicated database on loopback")
        self.base_url = config["base_url"].rstrip("/")
        self.headers = {
            "Authorization": f"bearer {config[actor]}",
            "X-Odoo-Database": config["database"],
            "Content-Type": "application/json",
        }
        self.namespace = namespace
        self.opener = build_opener(ProxyHandler({}))

    def _rpc(self, method: str, **payload: Any) -> Any:
        request = Request(
            f"{self.base_url}/json/2/res.partner/{method}",
            data=json.dumps(payload).encode(),
            headers=self.headers,
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=8) as response:
                return json.load(response)
        except HTTPError as error:
            with error:
                kind = json.load(error).get("name", "unknown")
            raise OdooRPCError(error.code, kind) from None

    def _rows(self, domain: list) -> list[dict]:
        return self._rpc("search_read", domain=domain, fields=["ref", "email"])

    def list_emails(self) -> dict[str, str]:
        rows = self._rows([["ref", "=like", self.namespace + "%"]])
        return {
            row["ref"].removeprefix(self.namespace): row["email"]
            for row in rows
            if row["ref"].startswith(self.namespace)
        }

    def _row(self, contact_id: str) -> dict | None:
        rows = self._rows([["ref", "=", self.namespace + contact_id]])
        if len(rows) > 1:
            raise ValueError("Benchmark contact reference is ambiguous")
        return rows[0] if rows else None

    def get(self, contact_id: str) -> str | None:
        row = self._row(contact_id)
        return row["email"] if row is not None else None

    def update(self, contact_id: str, email: str) -> str:
        row = self._row(contact_id)
        if row is None:
            raise ValueError("Contact does not exist")
        response = self._rpc(
            "belay_update_lab_email", ids=[row["id"]], ref=self.namespace + contact_id, email=email
        )
        return response["previous_email"]

    def create(self, contact_id: str, email: str) -> str:
        if self._row(contact_id) is not None:
            raise ValueError("Contact already exists")
        response = self._rpc(
            "belay_create_lab_contact",
            ref=self.namespace + contact_id,
            name=f"Synthetic contact {contact_id}",
            email=email,
        )
        return response["version"]

    def restore(self, contact_id: str, expected_email: str, previous_email: str) -> None:
        row = self._row(contact_id)
        if row is None:
            raise ValueError("Contact does not exist")
        self._rpc(
            "belay_restore_lab_email",
            ids=[row["id"]],
            ref=self.namespace + contact_id,
            expected_email=expected_email,
            previous_email=previous_email,
        )

    def remove(
        self, contact_id: str, expected_email: str, expected_version: str | None = None
    ) -> None:
        row = self._row(contact_id)
        if row is None or expected_version is None:
            raise ValueError("Imported contact or its creation version is missing")
        self._rpc(
            "belay_remove_lab_contact",
            ids=[row["id"]],
            ref=self.namespace + contact_id,
            expected_version=expected_version,
        )

    def reject_import_line(self) -> None:
        try:
            self._rpc(
                "create",
                vals_list=[{"ref": self.namespace + "INVALID", "type": "contact", "name": False}],
            )
        except OdooRPCError as error:
            if not error.kind.endswith(("ValidationError", "CheckViolation")):
                raise AssertionError(
                    "Odoo failed outside the contact validation constraint"
                ) from error
            raise
        raise AssertionError("Odoo unexpectedly accepted the unnamed contact")
