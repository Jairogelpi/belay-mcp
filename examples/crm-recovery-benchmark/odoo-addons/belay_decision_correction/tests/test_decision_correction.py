from datetime import datetime, timedelta
from uuid import uuid4

from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tests import HttpCase, TransactionCase, tagged
from odoo.tests.common import new_test_user


class DecisionCorrectionFixture:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ref = f"BELAYDECISION-{uuid4().hex}"
        cls.company = cls.env.company
        cls.company.country_id = cls.env.ref("base.es")
        cls.env.user.group_ids += cls.env.ref("product.group_product_pricelist")
        cls.original_tax = cls.env["account.tax"].create(
            {
                "name": "Belay original tax",
                "amount": 21,
                "price_include_override": "tax_excluded",
            }
        )
        cls.position = cls.env["account.fiscal.position"].create({"name": "Belay mapped tax"})
        cls.replacement_tax = cls.env["account.tax"].create(
            {
                "name": "Belay replacement tax",
                "amount": 10,
                "price_include_override": "tax_excluded",
                "original_tax_ids": [Command.set(cls.original_tax.ids)],
                "fiscal_position_ids": [Command.set(cls.position.ids)],
            }
        )
        cls.product = cls.env["product.product"].create(
            {
                "name": "Belay synthetic service",
                "type": "service",
                "list_price": 100,
                "taxes_id": [Command.set(cls.original_tax.ids)],
            }
        )
        cls.seller = new_test_user(
            cls.env, login="belay_correction_seller", groups="sales_team.group_sale_salesman"
        )
        cls.outsider = new_test_user(cls.env, login="belay_correction_outsider")
        cls.original, cls.replacement = cls.env["res.partner"].create(
            [
                {"name": "ALFA", "ref": f"{cls.ref}-ALFA"},
                {
                    "name": "BETA",
                    "ref": f"{cls.ref}-BETA",
                    "property_account_position_id": cls.position.id,
                },
            ]
        )
        for partner, price in [(cls.original, 100), (cls.replacement, 120)]:
            partner.property_product_pricelist = cls.env["product.pricelist"].create(
                {
                    "name": f"Belay {partner.name}",
                    "currency_id": cls.company.currency_id.id,
                    "item_ids": [Command.create({"compute_price": "fixed", "fixed_price": price})],
                }
            )
        cls.lead = cls.env["crm.lead"].with_user(cls.seller).create(
            {
                "name": cls.ref,
                "type": "opportunity",
                "partner_id": cls.original.id,
                "company_id": cls.company.id,
            }
        )
        cls.quote = cls._create_quote()
        cls.quote.order_line.discount = 12

    @classmethod
    def _create_quote(cls):
        context = cls.lead.action_new_quotation()["context"]
        return cls.env["sale.order"].with_user(cls.seller).with_context(**context).create(
            {"order_line": [Command.create({"product_id": cls.product.id, "product_uom_qty": 1})]}
        )


@tagged("post_install", "-at_install")
class TestDecisionCorrection(DecisionCorrectionFixture, TransactionCase):
    def _preview(self):
        return self.lead.belay_preview_customer_correction(self.original.id, self.replacement.id)

    def _apply(self, plan):
        return self.lead.belay_apply_customer_correction(
            self.original.id, self.replacement.id, plan["digest"]
        )

    def test_native_link_prices_and_taxes_with_rolled_back_preview(self):
        other = self.env["sale.order"].create({"partner_id": self.original.id})
        plan = self._preview()
        self.assertEqual(self.quote.opportunity_id.id, self.lead.id)
        self.assertEqual(plan["blockers"], [])
        before, after = plan["before"]["orders"][0], plan["after"]["orders"][0]
        self.assertEqual((before["id"], after["id"]), (self.quote.id, self.quote.id))
        pricelist = self.replacement.property_product_pricelist
        self.assertEqual(after["pricelist_id"], pricelist.id, after)
        self.assertEqual(pricelist._get_product_price(self.product, 1), 120, pricelist.item_ids)
        self.assertEqual((before["lines"][0]["price"], after["lines"][0]["price"]), (100, 120))
        self.assertEqual(before["lines"][0]["tax_ids"], self.original_tax.ids)
        self.assertEqual(after["lines"][0]["tax_ids"], self.replacement_tax.ids)
        self.assertEqual((before["total"], after["total"]), (106.48, 116.16))
        self.assertEqual(self.quote.partner_id.id, self.original.id)
        self.assertEqual(self.quote.amount_total, 106.48)
        self.assertEqual(self.lead.partner_id.id, self.original.id)

        self.lead.description = "<p>A seller's later note</p>"
        self.quote.note = "<p>Existing negotiated terms</p>"
        applied = self._apply(plan)
        self.assertEqual(applied["after"], plan["after"])
        self.assertEqual(self.lead.partner_id.id, self.replacement.id)
        self.assertEqual(self.quote.partner_id.id, self.replacement.id)
        self.assertEqual(self.quote.order_line.discount, 12)
        self.assertEqual(self.quote.amount_total, 116.16)
        self.assertIn("A seller's later note", self.lead.description)
        self.assertIn("Existing negotiated terms", self.quote.note)
        self.assertEqual(other.partner_id.id, self.original.id)

    def test_confirmed_order_blocks_the_whole_correction(self):
        confirmed = self._create_quote()
        confirmed.action_confirm()
        self.assertEqual(confirmed.state, "sale")
        plan = self._preview()
        self.assertEqual(plan["blockers"], [{"order_id": confirmed.id, "reason": "not_draft"}])
        self.assertIsNone(plan["after"])
        self.assertIsNone(plan["digest"])
        with self.assertRaises(UserError):
            self._apply(plan)
        self.assertEqual(self.lead.partner_id.id, self.original.id)
        self.assertEqual(self.quote.partner_id.id, self.original.id)
        self.assertEqual(confirmed.partner_id.id, self.original.id)

    def test_independently_linked_quote_needs_review(self):
        other = self._create_quote()
        other.origin = False
        plan = self._preview()
        self.assertEqual(plan["blockers"], [{"order_id": other.id, "reason": "unattributed"}])
        self.assertEqual(self.quote.partner_id.id, self.original.id)

    def test_manually_priced_quote_needs_review(self):
        self.quote.order_line.price_unit = 117
        plan = self._preview()
        self.assertEqual(
            plan["blockers"],
            [{"order_id": self.quote.id, "reason": "special_or_manually_priced_line"}],
        )
        self.assertIsNone(plan["digest"])
        self.assertEqual(self.quote.order_line.price_unit, 117)

    def test_price_rule_change_invalidates_the_preview(self):
        plan = self._preview()
        self.replacement.property_product_pricelist.item_ids.fixed_price = 130
        with self.assertRaisesRegex(UserError, "preview"):
            self._apply(plan)
        self.assertEqual(self.lead.partner_id.id, self.original.id)
        self.assertEqual(self.quote.amount_total, 106.48)

    def test_discount_change_invalidates_the_preview(self):
        plan = self._preview()
        self.quote.order_line.discount = 11
        with self.assertRaisesRegex(UserError, "preview"):
            self._apply(plan)
        self.assertEqual(self.quote.order_line.discount, 11)
        self.assertEqual(self.quote.partner_id.id, self.original.id)

    def test_unprivileged_user_cannot_preview(self):
        with self.assertRaises(AccessError):
            self.lead.with_user(self.outsider).belay_preview_customer_correction(
                self.original.id, self.replacement.id
            )

    def test_guard_rejects_an_unrelated_customer(self):
        other = self.env["res.partner"].create({"name": "Outside the decision"})
        with self.assertRaises(UserError):
            self.lead.belay_preview_customer_correction(self.original.id, other.id)


@tagged("post_install", "-at_install")
class TestDecisionCorrectionAPI(DecisionCorrectionFixture, HttpCase):
    def test_separate_api_calls_preview_apply_and_observe(self):
        key = self.env["res.users.apikeys"].with_user(self.seller)._generate(
            "rpc", "Belay correction test", datetime.now() + timedelta(minutes=10)
        )
        headers = {"Authorization": f"Bearer {key}", "X-Odoo-Database": self.env.cr.dbname}
        self.env.flush_all()
        payload = {
            "ids": self.lead.ids,
            "expected_partner_id": self.original.id,
            "replacement_partner_id": self.replacement.id,
        }
        preview = self.url_open(
            "/json/2/crm.lead/belay_preview_customer_correction", json=payload, headers=headers
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        plan = preview.json()
        self.assertEqual(plan["after"]["orders"][0]["total"], 116.16)

        observed_before = self._read_quote(headers)
        self.assertEqual(observed_before["amount_total"], 106.48)
        self.assertEqual(observed_before["partner_id"][0], self.original.id)

        applied = self.url_open(
            "/json/2/crm.lead/belay_apply_customer_correction",
            json={**payload, "preview_digest": plan["digest"]},
            headers=headers,
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(applied.json(), plan)
        observed_after = self._read_quote(headers)
        self.assertEqual(observed_after["amount_total"], 116.16)
        self.assertEqual(observed_after["partner_id"][0], self.replacement.id)

    def _read_quote(self, headers):
        response = self.url_open(
            "/json/2/sale.order/read",
            json={"ids": self.quote.ids, "fields": ["partner_id", "amount_total"]},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()[0]
