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
                "default_code": f"{cls.ref}-SERVICE",
                "type": "service",
                "list_price": 100,
                "taxes_id": [Command.set(cls.original_tax.ids)],
            }
        )
        cls.seller = new_test_user(
            cls.env, login="belay_correction_seller", groups="sales_team.group_sale_salesman"
        )
        cls.reviewer = new_test_user(
            cls.env,
            login="belay_correction_reviewer",
            groups="belay_decision_correction.group_correction_reviewer",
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
        cls.lead = cls.env["crm.lead"].with_user(cls.seller).browse(
            cls.env["crm.lead"].with_user(cls.seller).belay_open_customer_decision(
                cls.ref, cls.original.id
            )
        )
        cls.quote = cls._create_quote()
        cls.quote.order_line.discount = 12

    @classmethod
    def _create_quote(cls):
        order_id = cls.lead.belay_create_decision_quotation(cls.product.id, 1)
        return cls.env["sale.order"].with_user(cls.seller).browse(order_id)

    @classmethod
    def _create_manual_quote(cls):
        context = cls.lead.action_new_quotation()["context"]
        return cls.env["sale.order"].with_user(cls.seller).with_context(**context).create(
            {"order_line": [Command.create({"product_id": cls.product.id, "product_uom_qty": 1})]}
        )


@tagged("post_install", "-at_install")
class TestDecisionCorrection(DecisionCorrectionFixture, TransactionCase):
    def _preview(self):
        return self.lead.belay_preview_customer_correction(self.original.id, self.replacement.id)

    def _apply(self, plan):
        return self._approved_request(plan).belay_execute()

    def _submit(self, plan):
        request_id = self.lead.belay_request_customer_correction(
            self.original.id, self.replacement.id, plan["digest"]
        )
        return self.env["belay.crm.correction.request"].with_user(self.seller).browse(request_id)

    def _approved_request(self, plan):
        request = self._submit(plan)
        request.with_user(self.reviewer).belay_review(True, plan["digest"])
        return request

    def _open_correction_wizard(self):
        action = self.lead.action_belay_prepare_correction()
        return self.env[action["res_model"]].with_user(self.seller).with_context(
            **action["context"]
        ).create({"replacement_id": self.replacement.id})

    def test_decisions_tab_preserves_the_original_decision_and_scopes_the_change(self):
        other = self.env["sale.order"].create({"partner_id": self.original.id})
        original_note = "<p>Keep this delivery instruction</p>"
        self.quote.note = original_note
        view = self.lead.get_view(view_id=self.env.ref("crm.crm_lead_view_form").id)
        self.assertIn('name="belay_decisions"', view["arch"])
        self.assertEqual(self.lead.belay_decision_receipt_ids.order_id, self.quote)
        self.quote.name = "<b>Belay quoted name</b>"

        wizard = self._open_correction_wizard()
        wizard.action_preview()
        self.assertEqual(wizard.plan["before"]["orders"][0]["total"], 106.48)
        self.assertEqual(wizard.plan["after"]["orders"][0]["total"], 116.16)
        self.assertIn("116.16", wizard.preview_html)
        self.assertIn("&lt;b&gt;Belay quoted name&lt;/b&gt;", wizard.preview_html)
        self.assertEqual(self.lead.partner_id, self.original)

        action = wizard.action_submit()
        self.assertEqual(wizard.action_submit()["res_id"], action["res_id"])
        request = self.env[action["res_model"]].with_user(self.seller).browse(action["res_id"])
        self.assertEqual(request.lead_id, self.lead)
        self.assertIn("116.16", request.with_user(self.reviewer).preview_html)
        self.assertFalse(request.can_review)
        with self.assertRaises(AccessError):
            request.action_approve_preview()
        request.with_user(self.reviewer).action_approve_preview()
        self.assertTrue(request.can_apply)
        self.assertFalse(request.with_user(self.reviewer).can_apply)
        self.assertEqual(request.action_apply_preview()["res_id"], self.lead.id)
        self.assertEqual(request.state, "applied")
        self.assertEqual(request.reviewer_id, self.reviewer)
        self.assertEqual(self.quote.amount_total, 116.16)
        self.assertEqual(self.quote.order_line.discount, 12)
        self.assertEqual(self.quote.note, original_note)
        self.assertEqual(other.partner_id, self.original)
        self.assertEqual(self.lead.belay_decision_receipt_ids.partner_id, self.original)
        self.assertEqual(self.lead.belay_correction_request_ids, request)

    def test_review_action_requires_a_fresh_preview_when_the_quote_changes(self):
        wizard = self._open_correction_wizard()
        wizard.action_preview()
        request_id = wizard.action_submit()["res_id"]
        request = self.env["belay.crm.correction.request"].with_user(self.reviewer).browse(
            request_id
        )
        self.quote.order_line.discount = 11
        with self.assertRaisesRegex(UserError, "preview"):
            request.action_approve_preview()
        self.assertEqual(request.state, "pending")
        self.assertEqual(self.lead.partner_id, self.original)
        request.action_reject_preview()
        self.assertEqual(request.state, "rejected")

    def test_wizard_displays_blockers_and_cannot_submit_them(self):
        self._create_manual_quote()
        wizard = self._open_correction_wizard()
        wizard.action_preview()
        self.assertIn("recorded decision", wizard.preview_html)
        self.assertFalse(wizard.can_submit)
        with self.assertRaises(UserError):
            wizard.action_submit()

    def test_inbox_and_decision_history_respect_company_and_actor(self):
        wizard = self._open_correction_wizard()
        wizard.action_preview()
        request_id = wizard.action_submit()["res_id"]
        requests = self.env["belay.crm.correction.request"]
        self.assertTrue(requests.with_user(self.reviewer).search([("id", "=", request_id)]))
        with self.assertRaises(AccessError):
            requests.with_user(self.outsider).browse(request_id).check_access("read")
        other_company = self.env["res.company"].create({"name": "Other Belay company"})
        self.reviewer.company_ids += other_company
        self.assertFalse(
            requests.with_user(self.reviewer)
            .with_context(allowed_company_ids=[other_company.id])
            .search([("id", "=", request_id)])
        )
        manual = self.env["crm.lead"].with_user(self.seller).create({"name": "Manual opportunity"})
        self.assertFalse(manual.belay_can_propose)
        with self.assertRaises(UserError):
            manual.action_belay_prepare_correction()

    def test_decisions_tab_is_translated_in_spanish(self):
        self.env["res.lang"]._activate_lang("es_ES")
        self.env["ir.module.module"].search(
            [("name", "=", "belay_decision_correction")]
        )._update_translations(filter_lang=["es_ES"])
        view = self.lead.with_context(lang="es_ES").get_view(
            view_id=self.env.ref("crm.crm_lead_view_form").id
        )
        self.assertIn('string="Decisiones"', view["arch"])
        self.assertIn('string="Corregir cliente"', view["arch"])

    def test_native_link_prices_and_taxes_with_rolled_back_preview(self):
        other = self.env["sale.order"].create({"partner_id": self.original.id})
        plan = self._preview()
        self.assertEqual(self.quote.opportunity_id.id, self.lead.id)
        self.assertEqual(plan["blockers"], [])
        receipts = self.env["belay.crm.decision.receipt"]
        decision = receipts.browse(plan["decision_receipt_id"])
        effect = receipts.browse(plan["quotation_receipt_ids"])
        self.assertEqual(decision.create_uid, self.seller)
        self.assertEqual(decision.lead_id, self.lead)
        self.assertEqual(effect.decision_id, decision)
        self.assertEqual(effect.order_id, self.quote)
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
        other = self._create_manual_quote()
        self.assertEqual(other.origin, self.lead.name)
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
        request = self._approved_request(plan)
        self.replacement.property_product_pricelist.item_ids.fixed_price = 130
        with self.assertRaisesRegex(UserError, "preview"):
            request.belay_execute()
        self.assertEqual(self.lead.partner_id.id, self.original.id)
        self.assertEqual(self.quote.amount_total, 106.48)

    def test_discount_change_invalidates_the_preview(self):
        plan = self._preview()
        request = self._approved_request(plan)
        self.quote.order_line.discount = 11
        with self.assertRaisesRegex(UserError, "preview"):
            request.belay_execute()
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

    def test_requester_cannot_approve_or_apply_a_pending_request(self):
        plan = self._preview()
        request = self._submit(plan)
        self.seller.group_ids += self.env.ref("belay_decision_correction.group_correction_reviewer")
        with self.assertRaises(AccessError):
            request.belay_review(True, plan["digest"])
        with self.assertRaises(UserError):
            request.belay_execute()
        self.assertEqual(self.quote.partner_id, self.original)

    def test_normal_orm_cannot_fabricate_receipts_or_approvals(self):
        plan = self._preview()
        request = self._submit(plan)
        with self.assertRaises(AccessError):
            request.write({"state": "approved"})
        with self.assertRaises(AccessError):
            request.with_user(self.reviewer).write({"state": "approved"})
        receipts = self.env["belay.crm.decision.receipt"].with_user(self.seller)
        with self.assertRaises(AccessError):
            receipts.create({"reference": "false"})
        with self.assertRaises(AccessError):
            receipts.search([("lead_id", "=", self.lead.id)], limit=1).write({"reference": "false"})

    def test_reviewer_is_bound_to_the_exact_plan_and_can_reject(self):
        plan = self._preview()
        request = self._submit(plan)
        with self.assertRaises(UserError):
            request.with_user(self.reviewer).belay_review(True, "different")
        request.with_user(self.reviewer).belay_review(False, plan["digest"])
        with self.assertRaises(UserError):
            request.belay_execute()
        self.assertEqual(request.state, "rejected")

    def test_an_attributed_quotation_cannot_silently_leave_the_scope(self):
        self.quote.opportunity_id = False
        plan = self._preview()
        self.assertIn(
            {"order_id": self.quote.id, "reason": "traced_quotation_detached"}, plan["blockers"]
        )
        self.assertIsNone(plan["digest"])

    def test_request_cannot_be_approved_through_caller_defaults(self):
        plan = self._preview()
        request_id = self.lead.with_context(
            default_state="approved", default_reviewer_id=self.reviewer.id
        ).belay_request_customer_correction(self.original.id, self.replacement.id, plan["digest"])
        request = self.env["belay.crm.correction.request"].with_user(self.seller).browse(request_id)
        self.assertEqual(request.state, "pending")
        self.assertFalse(request.reviewer_id)
        with self.assertRaises(UserError):
            request.belay_execute()

    def test_execution_is_idempotent_and_records_the_actors(self):
        plan = self._preview()
        request = self._approved_request(plan)
        with self.assertRaises(AccessError):
            request.with_user(self.reviewer).belay_execute()
        self.assertEqual(request.belay_execute(), request.belay_execute())
        self.assertEqual(request.state, "applied")
        self.assertEqual(request.create_uid, self.seller)
        self.assertEqual(request.reviewer_id, self.reviewer)
        self.assertTrue(request.applied_at)
        self.assertEqual(self.quote.amount_total, 116.16)


@tagged("post_install", "-at_install")
class TestDecisionCorrectionAPI(DecisionCorrectionFixture, HttpCase):
    def _run_browser_flow(self, path, user, steps):
        wait_for = """
            async function waitFor(find) {
                for (let attempt = 0; attempt < 160; attempt++) {
                    const item = find();
                    if (item) {
                        return item;
                    }
                    await new Promise(resolve => setTimeout(resolve, 125));
                }
                throw new Error("Expected control or data was not visible: " + find);
            }
            const visible = selector => {
                const element = document.querySelector(selector);
                return element?.getClientRects().length && element;
            };
        """
        self.browser_js(
            path,
            f"(async () => {{{wait_for}{steps}console.log('test successful');}})()",
            ready="Boolean(document.querySelector('.o_web_client'))",
            login=user.login,
        )

    def test_decisions_tab_in_the_browser_with_two_accounts(self):
        lead_path = f"/odoo/crm.lead/{self.lead.id}"
        self._run_browser_flow(
            lead_path,
            self.seller,
            """
                (await waitFor(() => visible('a[name="belay_decisions"]'))).click();
                await waitFor(() => document.body.innerText.includes("opportunity:"));
                const correct = await waitFor(
                    () => visible('button[name="action_belay_prepare_correction"]')
                );
                correct.click();
                const input = await waitFor(() => visible('.modal [name="replacement_id"] input'));
                input.focus();
                input.value = 'BETA';
                input.dispatchEvent(new Event('input', {bubbles: true}));
                (await waitFor(() => Array.from(
                    document.querySelectorAll('.o-autocomplete--dropdown-item a')
                ).find(option => option.innerText.trim() === 'BETA'))).click();
                (await waitFor(() => visible('.modal button[name="action_preview"]'))).click();
                await waitFor(() => document.querySelector('.modal')?.innerText.includes('116.16'));
                (await waitFor(() => visible('.modal button[name="action_submit"]'))).click();
                await waitFor(() => visible('.o_form_sheet [name="preview_html"]'));
                if (visible('button[name="action_approve_preview"]')) {
                    throw new Error('Requester sees an approval control.');
                }
            """,
        )
        request = self.lead.belay_correction_request_ids
        self.assertEqual(len(request), 1)
        self.assertEqual(request.state, "pending")
        self.assertEqual(self.quote.amount_total, 106.48)
        inbox = self.env.ref("belay_decision_correction.action_correction_reviews")
        self._run_browser_flow(
            f"/odoo/action-{inbox.id}",
            self.reviewer,
            """
                const customer = await waitFor(() => Array.from(
                    document.querySelectorAll('.o_data_row td[name="replacement_id"]')
                ).find(cell => cell.innerText.trim() === 'BETA'));
                customer.click();
                await waitFor(() => document.body.innerText.includes('116.16'));
                (await waitFor(() => visible('button[name="action_approve_preview"]'))).click();
                await waitFor(() => visible('.o_statusbar_status .o_arrow_button_current')
                    ?.innerText.trim() === 'Approved');
                if (visible('button[name="action_apply_preview"]')) {
                    throw new Error('Reviewer sees an apply control.');
                }
            """,
        )
        self.assertEqual(request.state, "approved")
        self.assertEqual(self.quote.amount_total, 106.48)
        self._run_browser_flow(
            f"/odoo/{request._name}/{request.id}",
            self.seller,
            """
                (await waitFor(() => visible('button[name="action_apply_preview"]'))).click();
                (await waitFor(() => visible('a[name="belay_decisions"]'))).click();
                await waitFor(() => document.body.innerText.includes('Applied'));
            """,
        )
        self.assertEqual(request.state, "applied")
        self.assertEqual(self.quote.amount_total, 116.16)

    def test_separate_api_calls_preview_apply_and_observe(self):
        key = self.env["res.users.apikeys"].with_user(self.seller)._generate(
            "rpc", "Belay correction test", datetime.now() + timedelta(minutes=10)
        )
        headers = {"Authorization": f"Bearer {key}", "X-Odoo-Database": self.env.cr.dbname}
        reviewer_key = self.env["res.users.apikeys"].with_user(self.reviewer)._generate(
            "rpc", "Belay reviewer test", datetime.now() + timedelta(minutes=10)
        )
        reviewer_headers = {**headers, "Authorization": f"Bearer {reviewer_key}"}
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

        submitted = self.url_open(
            "/json/2/crm.lead/belay_request_customer_correction",
            json={**payload, "preview_digest": plan["digest"]},
            headers=headers,
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        legacy_apply = self.url_open(
            "/json/2/crm.lead/belay_apply_customer_correction",
            json={**payload, "preview_digest": plan["digest"]},
            headers=headers,
        )
        self.assertEqual(legacy_apply.status_code, 404, legacy_apply.text)
        review_copy = self.url_open(
            "/json/2/belay.crm.correction.request/read",
            json={"ids": [submitted.json()], "fields": ["plan", "state"]},
            headers=reviewer_headers,
        )
        self.assertEqual(review_copy.status_code, 200, review_copy.text)
        stored = review_copy.json()[0]
        self.assertEqual(stored["state"], "pending")
        self.assertEqual(stored["plan"], plan)
        review_payload = {
            "ids": [submitted.json()],
            "preview_digest": stored["plan"]["digest"],
            "approve": True,
        }
        own_review = self.url_open(
            "/json/2/belay.crm.correction.request/belay_review",
            json=review_payload,
            headers=headers,
        )
        self.assertEqual(own_review.status_code, 403, own_review.text)
        reviewed = self.url_open(
            "/json/2/belay.crm.correction.request/belay_review",
            json=review_payload,
            headers=reviewer_headers,
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(self._read_quote(headers)["amount_total"], 106.48)
        applied = self.url_open(
            "/json/2/belay.crm.correction.request/belay_execute",
            json={"ids": [submitted.json()]},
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
