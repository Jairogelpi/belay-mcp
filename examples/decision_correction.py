"""Demonstrate changing an executed CRM decision in a disposable SQLite database."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Effect:
    effect_id: str
    parent: str
    resource: str
    field: str
    residual: str = ""


DECISION = "select-customer-42"
ORIGINAL_CUSTOMER = "ALFA"
DISCOUNT_LIMITS = {"BETA": 15, "GAMMA": 10}
# Recorded in execution order. The other opportunity has its own source decision.
EFFECTS = (
    Effect("set-opportunity", DECISION, "opportunity-42", "customer"),
    Effect("draft-quote", "set-opportunity", "quote-73", "customer"),
    Effect("schedule-follow-up", "draft-quote", "follow-up-91", "customer"),
    Effect(
        "deliver-quote",
        "draft-quote",
        "sent-mail-44",
        "recipient",
        "quote email already sent to ALFA",
    ),
    Effect("set-other-opportunity", "select-customer-99", "opportunity-99", "customer"),
)


class CorrectionBlocked(RuntimeError):
    """The correction needs a new preview or a business decision."""


@dataclass(frozen=True)
class Change:
    effect_id: str
    resource: str
    field: str
    before: str
    after: str
    revision: int


@dataclass(frozen=True)
class Plan:
    decision_id: str
    replacement: str
    changes: tuple[Change, ...]
    conflicts: tuple[str, ...]
    blocking_rules: tuple[str, ...]
    residual_effects: tuple[str, ...]

    @property
    def digest(self) -> str:
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@contextmanager
def demo_database() -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(":memory:", isolation_level=None)
    try:
        db.execute(
            "CREATE TABLE crm_fields (resource TEXT, name TEXT, value TEXT NOT NULL, "
            "revision INTEGER NOT NULL, PRIMARY KEY (resource, name))"
        )
        db.executemany(
            "INSERT INTO crm_fields VALUES (?, ?, ?, ?)",
            [
                *((effect.resource, effect.field, ORIGINAL_CUSTOMER, 1) for effect in EFFECTS),
                ("opportunity-42", "note", "Confirm delivery date", 2),
                ("quote-73", "discount", "12%", 2),
                ("follow-up-91", "status", "scheduled", 1),
            ],
        )
        yield db
    finally:
        db.close()


def read(db: sqlite3.Connection, resource: str, field: str) -> tuple[str, int] | None:
    row = db.execute(
        "SELECT value, revision FROM crm_fields WHERE resource = ? AND name = ?", (resource, field)
    ).fetchone()
    return (row[0], row[1]) if row is not None else None


def discount_conflicts(db: sqlite3.Connection, replacement: str) -> tuple[str, ...]:
    current = read(db, "quote-73", "discount")
    if current is None:
        return ("quote-73: discount is missing",)
    discount = current[0]
    number = discount.removesuffix("%")
    if number == discount or not number.isascii() or not number.isdecimal() or len(number) > 3:
        return ("quote-73: discount is invalid",)
    limit = DISCOUNT_LIMITS[replacement]
    if int(number) > limit:
        return (
            f"quote-73: {replacement} allows at most {limit}% discount; "
            f"current discount is {discount}",
        )
    return ()


def preview(db: sqlite3.Connection, replacement: str) -> Plan:
    if replacement not in DISCOUNT_LIMITS:
        raise ValueError("Select a replacement customer from the synthetic CRM")
    affected = {DECISION}
    changes: list[Change] = []
    conflicts: list[str] = []
    residual_effects: list[str] = []
    for effect in EFFECTS:
        if effect.parent not in affected:
            continue
        affected.add(effect.effect_id)
        if effect.residual:
            residual_effects.append(effect.residual)
            continue
        current = read(db, effect.resource, effect.field)
        if current == (ORIGINAL_CUSTOMER, 1):
            value, revision = current
            changes.append(
                Change(
                    effect.effect_id, effect.resource, effect.field, value, replacement, revision
                )
            )
        elif current is None or current[0] != replacement:
            conflicts.append(effect.resource)
    return Plan(
        DECISION,
        replacement,
        tuple(changes),
        tuple(conflicts),
        discount_conflicts(db, replacement),
        tuple(residual_effects),
    )


def apply(db: sqlite3.Connection, plan: Plan, *, approval: str) -> tuple[str, ...]:
    if approval != plan.digest:
        raise CorrectionBlocked("The correction does not match the approved preview")
    if plan.conflicts or plan.blocking_rules:
        raise CorrectionBlocked("CRM field conflicts or business rules require review")

    db.execute("BEGIN IMMEDIATE")
    try:
        if preview(db, plan.replacement) != plan:
            raise CorrectionBlocked("CRM state changed after the preview")
        for change in plan.changes:
            db.execute(
                "UPDATE crm_fields SET value = ?, revision = revision + 1 "
                "WHERE resource = ? AND name = ?",
                (change.after, change.resource, change.field),
            )
        for change in plan.changes:
            if read(db, change.resource, change.field) != (change.after, change.revision + 1):
                raise CorrectionBlocked("CRM verification failed")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return tuple(change.resource for change in plan.changes)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--customer", choices=DISCOUNT_LIMITS, default="BETA")
    parser.add_argument("--apply", action="store_true", help="Apply to the synthetic database")
    args = parser.parse_args()
    with demo_database() as db:
        plan = preview(db, args.customer)
        blocked = bool(plan.conflicts or plan.blocking_rules)
        result: dict[str, object] = {
            "preview": asdict(plan),
            "digest": plan.digest,
            "blocked": blocked,
        }
        if args.apply and not blocked:
            verified = apply(db, plan, approval=plan.digest)
            result["verified_changes"] = verified
            result["observed"] = {
                resource: dict(
                    db.execute("SELECT name, value FROM crm_fields WHERE resource = ?", (resource,))
                )
                for resource in (*verified, "opportunity-99", "sent-mail-44")
            }
        print(json.dumps(result, indent=2))
        return 2 if args.apply and blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
