from uuid import uuid4

from odoo import Command
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase


class TestContactRecovery(TransactionCase):
    def setUp(self):
        super().setUp()
        self.ref = f"BELAYBENCH-{uuid4().hex}-CASE"
        self.partner = self.env["res.partner"].create(
            {"ref": self.ref, "name": "Belay recovery test", "email": "import@example.test"}
        )

    def test_restore_keeps_unrelated_fields(self):
        self.partner.phone = "555-0101"
        self.partner.belay_restore_lab_email(
            self.ref, "import@example.test", "original@example.test"
        )
        self.assertEqual(self.partner.email, "original@example.test")
        self.assertEqual(self.partner.phone, "555-0101")

    def test_read_only_user_cannot_restore_or_delete(self):
        reader = (
            self.env["res.users"]
            .with_context(no_reset_password=True)
            .create(
                {
                    "name": "Belay lab reader",
                    "login": f"belay-reader-{uuid4().hex}",
                    "group_ids": [Command.set([self.env.ref("base.group_user").id])],
                }
            )
        )
        partner = self.partner.with_user(reader)
        self.assertEqual(partner.email, "import@example.test")
        with self.assertRaises(AccessError):
            partner.belay_restore_lab_email(self.ref, "import@example.test", "old@example.test")
        with self.assertRaises(AccessError):
            partner.belay_remove_lab_contact(self.ref, self.partner._belay_version())

    def test_belay_methods_refuse_non_lab_contacts(self):
        other = self.env["res.partner"].create({"ref": "CUSTOMER-REF", "name": "Other contact"})
        with self.assertRaises(UserError):
            other.belay_restore_lab_email(other.ref, False, "old@example.test")
        self.assertFalse(other.email)
