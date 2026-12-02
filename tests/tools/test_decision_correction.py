import pytest
from examples.decision_correction import CorrectionBlocked, apply, demo_database, preview, read


def test_preview_only_targets_effects_linked_to_the_selected_decision() -> None:
    with demo_database() as db:
        plan = preview(db, "BETA")
        assert [(change.resource, change.before, change.after) for change in plan.changes] == [
            ("opportunity-42", "ALFA", "BETA"),
            ("quote-73", "ALFA", "BETA"),
            ("follow-up-91", "ALFA", "BETA"),
        ]
        assert plan.residual_effects == ("quote email already sent to ALFA",)
        assert read(db, "quote-73", "customer")[0] == "ALFA"


def test_correction_preserves_manual_edits_and_unrelated_uses_of_the_same_customer() -> None:
    with demo_database() as db:
        plan = preview(db, "BETA")
        db.execute(
            "UPDATE crm_fields SET value = ?, revision = revision + 1 "
            "WHERE resource = ? AND name = ?",
            ("Follow up Friday", "opportunity-42", "note"),
        )
        updated = apply(db, plan, approval=plan.digest)
        assert updated == ("opportunity-42", "quote-73", "follow-up-91")
        assert read(db, "opportunity-42", "note")[0] == "Follow up Friday"
        assert read(db, "quote-73", "discount")[0] == "12%"
        assert read(db, "opportunity-99", "customer")[0] == "ALFA"
        assert read(db, "sent-mail-44", "recipient")[0] == "ALFA"
        assert preview(db, "BETA").changes == ()


def test_a_same_field_edit_after_approval_aborts_the_whole_transaction() -> None:
    with demo_database() as db:
        plan = preview(db, "BETA")
        db.execute(
            "UPDATE crm_fields SET value = ?, revision = revision + 1 "
            "WHERE resource = ? AND name = ?",
            ("GAMMA", "quote-73", "customer"),
        )
        with pytest.raises(CorrectionBlocked, match="CRM state changed"):
            apply(db, plan, approval=plan.digest)
        assert read(db, "opportunity-42", "customer")[0] == "ALFA"
        assert read(db, "quote-73", "customer")[0] == "GAMMA"
        assert read(db, "follow-up-91", "customer")[0] == "ALFA"


def test_an_existing_same_field_edit_requires_review_even_if_value_was_restored() -> None:
    with demo_database() as db:
        db.execute(
            "UPDATE crm_fields SET revision = revision + 2 WHERE resource = ? AND name = ?",
            ("quote-73", "customer"),
        )
        plan = preview(db, "BETA")
        assert plan.conflicts == ("quote-73",)
        with pytest.raises(CorrectionBlocked, match="review"):
            apply(db, plan, approval=plan.digest)
        assert read(db, "quote-73", "customer") == ("ALFA", 3)


def test_approval_is_bound_to_the_preview() -> None:
    with demo_database() as db:
        first = preview(db, "BETA")
        second = preview(db, "GAMMA")
        with pytest.raises(CorrectionBlocked, match="approved preview"):
            apply(db, second, approval=first.digest)
        assert read(db, "opportunity-42", "customer")[0] == "ALFA"


def test_failed_read_back_rolls_back_all_writes() -> None:
    with demo_database() as db:
        plan = preview(db, "BETA")
        db.execute(
            "CREATE TRIGGER ignore_quote BEFORE UPDATE ON crm_fields "
            "WHEN NEW.resource = 'quote-73' BEGIN SELECT RAISE(IGNORE); END"
        )
        with pytest.raises(CorrectionBlocked, match="verification failed"):
            apply(db, plan, approval=plan.digest)
        assert read(db, "opportunity-42", "customer")[0] == "ALFA"
        assert read(db, "quote-73", "customer")[0] == "ALFA"


def test_a_missing_record_blocks_correction() -> None:
    with demo_database() as db:
        db.execute("DELETE FROM crm_fields WHERE resource = ?", ("follow-up-91",))
        plan = preview(db, "BETA")
        assert plan.conflicts == ("follow-up-91",)
        with pytest.raises(CorrectionBlocked, match="review"):
            apply(db, plan, approval=plan.digest)


def test_replacement_customer_can_conflict_with_the_preserved_manual_discount() -> None:
    with demo_database() as db:
        beta = preview(db, "BETA")
        gamma = preview(db, "GAMMA")
        assert beta.blocking_rules == ()
        assert gamma.blocking_rules == (
            "quote-73: GAMMA allows at most 10% discount; current discount is 12%",
        )
        with pytest.raises(CorrectionBlocked, match="review"):
            apply(db, gamma, approval=gamma.digest)
        assert read(db, "quote-73", "discount")[0] == "12%"
        assert read(db, "opportunity-42", "customer")[0] == "ALFA"


def test_a_discount_change_that_breaks_the_rule_invalidates_an_approved_plan() -> None:
    with demo_database() as db:
        plan = preview(db, "BETA")
        db.execute(
            "UPDATE crm_fields SET value = ?, revision = revision + 1 "
            "WHERE resource = ? AND name = ?",
            ("20%", "quote-73", "discount"),
        )
        with pytest.raises(CorrectionBlocked, match="CRM state changed"):
            apply(db, plan, approval=plan.digest)
        assert read(db, "quote-73", "discount")[0] == "20%"
        assert read(db, "opportunity-42", "customer")[0] == "ALFA"
