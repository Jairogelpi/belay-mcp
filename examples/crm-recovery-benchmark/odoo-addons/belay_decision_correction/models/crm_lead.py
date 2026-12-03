"""Reconcile a synthetic opportunity and its native Odoo quotations."""

import hashlib
import json
import math
import re
from contextlib import closing

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Command
from odoo.tools import SQL

_LAB_REFERENCE = re.compile(r"BELAYDECISION-[0-9a-f]{32}")


class CrmLead(models.Model):
    _inherit = "crm.lead"

    belay_decision_receipt_ids = fields.One2many(
        "belay.crm.decision.receipt", "lead_id", string="Decision history"
    )
    belay_correction_request_ids = fields.One2many(
        "belay.crm.correction.request", "lead_id", string="Corrections"
    )
    belay_can_propose = fields.Boolean(compute="_compute_belay_can_propose")

    @api.depends("name", "type", "partner_id", "belay_decision_receipt_ids.partner_id")
    @api.depends_context("uid", "company")
    def _compute_belay_can_propose(self):
        for lead in self:
            lead.belay_can_propose = bool(
                lead.env.cr.dbname == "belay_crm_benchmark"
                and lead.type == "opportunity"
                and _LAB_REFERENCE.fullmatch(lead.name or "")
                and any(
                    not receipt.decision_id
                    and receipt.create_uid == lead.env.user
                    and receipt.partner_id == lead.partner_id
                    for receipt in lead.belay_decision_receipt_ids
                )
            )

    def action_belay_prepare_correction(self):
        self.ensure_one()
        self.check_access("read")
        if not self.belay_can_propose:
            raise UserError(
                self.env._("This opportunity has no customer decision you can correct.")
            )
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Preview customer correction"),
            "res_model": "belay.crm.correction.preview",
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "new",
            "context": {"default_lead_id": self.id},
        }

    def _belay_check_lab(self, reference):
        if self.env.cr.dbname != "belay_crm_benchmark":
            raise UserError(self.env._("Decision correction is restricted to the disposable lab."))
        if not isinstance(reference, str) or not _LAB_REFERENCE.fullmatch(reference):
            raise UserError(self.env._("Select a synthetic lab opportunity."))

    def _belay_check_customers(self, partners, reference, company):
        partners.check_access("read")
        for partner in partners:
            if (
                not re.fullmatch(rf"{reference}-[A-Z0-9]+", partner.ref or "")
                or not partner.active
                or (partner.company_id and partner.company_id != company)
            ):
                raise UserError(self.env._("Both customers must belong to this lab decision."))

    @api.model
    def belay_open_customer_decision(self, reference, partner_id):
        """Create a native opportunity and record which account selected its customer."""
        self._belay_check_lab(reference)
        partner = self.env["res.partner"].browse(partner_id).exists()
        if len(partner) != 1:
            raise UserError(self.env._("Select one synthetic customer."))
        company = self.env.company
        self._belay_check_customers(partner, reference, company)
        with self.env.cr.savepoint():
            lead = self.with_context({}, allowed_company_ids=[company.id]).create(
                {
                    "name": reference,
                    "type": "opportunity",
                    "partner_id": partner.id,
                    "company_id": company.id,
                }
            )
            self.env["belay.crm.decision.receipt"]._belay_create_record(
                {
                    "reference": f"opportunity:{lead.id}",
                    "lead_id": lead.id,
                    "partner_id": lead.partner_id.id,
                    "company_id": lead.company_id.id,
                }
            )
        return lead.id

    def _belay_decision_receipt(self):
        receipt = self.env["belay.crm.decision.receipt"].search(
            [("reference", "=", f"opportunity:{self.id}"), ("company_id", "=", self.company_id.id)],
            limit=1,
        )
        if not receipt or receipt.create_uid != self.env.user:
            raise AccessError(self.env._("This account has no creation receipt for the decision."))
        return receipt

    def belay_create_decision_quotation(self, product_id, quantity):
        """Create a native quotation and record its causal link in the same transaction."""
        self.ensure_one()
        self._belay_correction_lock(self)
        self._belay_check_lab(self.name)
        decision = self._belay_decision_receipt()
        if self.partner_id != decision.partner_id:
            raise UserError(self.env._("The recorded customer changed."))
        self._belay_check_customers(self.partner_id, self.name, self.company_id)
        product = self.env["product.product"].browse(product_id).exists()
        product.check_access("read")
        if (
            len(product) != 1
            or product.default_code != f"{self.name}-SERVICE"
            or type(quantity) not in (int, float)
            or not math.isfinite(quantity)
            or quantity <= 0
        ):
            raise UserError(self.env._("Select a lab product and a finite positive quantity."))
        with self.env.cr.savepoint():
            context = self.action_new_quotation()["context"]
            orders = self.env["sale.order"].with_context(
                context, allowed_company_ids=[self.company_id.id]
            )
            order = orders.create(
                {
                    "order_line": [
                        Command.create({"product_id": product.id, "product_uom_qty": quantity})
                    ],
                }
            )
            self.env["belay.crm.decision.receipt"]._belay_create_record(
                {
                    "reference": f"quotation:{order.id}",
                    "lead_id": order.opportunity_id.id,
                    "partner_id": order.partner_id.id,
                    "company_id": order.company_id.id,
                    "decision_id": decision.id,
                    "order_id": order.id,
                }
            )
        return order.id

    def _belay_correction_scope(self, expected_partner_id, replacement_partner_id):
        self.ensure_one()
        if self.env.cr.dbname != "belay_crm_benchmark":
            raise UserError(self.env._("Decision correction is restricted to the disposable lab."))
        self._belay_correction_lock(self)
        self._belay_check_lab(self.name)
        if self.type != "opportunity":
            raise UserError(self.env._("Select a synthetic lab opportunity."))
        decision = self._belay_decision_receipt()
        if self.partner_id != decision.partner_id or decision.partner_id.id != expected_partner_id:
            raise UserError(self.env._("The opportunity customer changed before correction."))
        replacement = self.env["res.partner"].browse(replacement_partner_id).exists()
        if len(replacement) != 1 or replacement == self.partner_id:
            raise UserError(self.env._("Select a different synthetic customer."))
        self._belay_check_customers(self.partner_id | replacement, self.name, self.company_id)

        # Find every linked row before applying record rules. A hidden quotation or
        # line must make the whole operation fail its access check.
        sale_orders = self.env["sale.order"]
        order_ids = self.env.execute_query(
            SQL(
                "SELECT id FROM sale_order WHERE opportunity_id = %s ORDER BY id",
                self.id,
                to_flush=sale_orders._fields["opportunity_id"],
            )
        )
        orders = sale_orders.browse([row[0] for row in order_ids])
        self._belay_correction_lock(orders)
        if orders:
            sale_lines = self.env["sale.order.line"]
            line_ids = self.env.execute_query(
                SQL(
                    "SELECT id FROM sale_order_line WHERE order_id IN %s ORDER BY id",
                    tuple(orders.ids),
                    to_flush=sale_lines._fields["order_id"],
                )
            )
            self._belay_correction_lock(sale_lines.browse([row[0] for row in line_ids]))
        return orders, replacement, decision

    def _belay_correction_lock(self, records):
        if records:
            records.check_access("read")
            records.check_access("write")
            if records.try_lock_for_update() != records:
                raise UserError(self.env._("A linked record is being edited. Preview again."))

    def _belay_correction_blockers(self, orders, traced_orders):
        blockers = [
            {"order_id": order.id, "reason": "traced_quotation_detached"}
            for order in traced_orders - orders
        ]
        if not orders and not blockers:
            return [{"reason": "no_linked_quotations"}]
        for order in orders:
            reason = None
            if order not in traced_orders or order.company_id != self.company_id:
                reason = "unattributed"
            elif order.state != "draft" or order.locked:
                reason = "not_draft"
            elif order.partner_id != self.partner_id:
                reason = "different_customer"
            elif any(
                line.is_downpayment
                or line.is_expense
                or line.product_id.type == "combo"
                or line.currency_id.compare_amounts(line.price_unit, line.technical_price_unit)
                for line in order._get_update_prices_lines()
            ):
                reason = "special_or_manually_priced_line"
            if reason:
                blockers.append({"order_id": order.id, "reason": reason})
        return blockers

    def _belay_correction_snapshot(self, orders):
        return {
            "opportunity_id": self.id,
            "partner_id": self.partner_id.id,
            "orders": [
                {
                    "id": order.id,
                    "partner_id": order.partner_id.id,
                    "invoice_address_id": order.partner_invoice_id.id,
                    "shipping_address_id": order.partner_shipping_id.id,
                    "payment_term_id": order.payment_term_id.id,
                    "pricelist_id": order.pricelist_id.id,
                    "fiscal_position_id": order.fiscal_position_id.id,
                    "currency_id": order.currency_id.id,
                    "untaxed": order.amount_untaxed,
                    "tax": order.amount_tax,
                    "total": order.amount_total,
                    "lines": [
                        {
                            "id": line.id,
                            "product_id": line.product_id.id,
                            "uom_id": line.product_uom_id.id,
                            "quantity": line.product_uom_qty,
                            "price": line.price_unit,
                            "discount": line.discount,
                            "tax_ids": sorted(line.tax_ids.ids),
                        }
                        for line in order._get_update_prices_lines().sorted("id")
                    ],
                }
                for order in orders
            ],
        }

    def _belay_change_customer(self, orders, replacement):
        partner_values = {"partner_id": replacement.id}
        orders = orders.with_context(tracking_disable=True)
        notes = {order.id: order.note for order in orders}
        discounts = {line.id: line.discount for line in orders.order_line}
        self.with_context(tracking_disable=True).write(partner_values)
        orders.write(partner_values)
        for order in orders:
            order._recompute_prices()
            order._recompute_taxes()
        self.env.flush_all()
        for order in orders:
            if order.note != notes[order.id]:
                order.note = notes[order.id]
        for line in orders.order_line:
            if line.discount != discounts[line.id]:
                line.discount = discounts[line.id]
        self.env.flush_all()
        return self._belay_correction_snapshot(orders)

    def _belay_correction_plan(self, orders, replacement, decision):
        effects = self.env["belay.crm.decision.receipt"].search(
            [("decision_id", "=", decision.id)], order="id"
        )
        traced_orders = effects.order_id
        traced_orders.check_access("read")
        plan = {
            "before": self._belay_correction_snapshot(orders),
            "after": None,
            "blockers": self._belay_correction_blockers(orders, traced_orders),
            "digest": None,
            "decision_receipt_id": decision.id,
            "quotation_receipt_ids": effects.ids,
        }
        if not plan["blockers"]:
            with closing(self.env.cr.savepoint()):
                plan["after"] = self._belay_change_customer(orders, replacement)
            payload = json.dumps(
                {"database": self.env.cr.dbname, "actor": self.env.uid, "plan": plan},
                sort_keys=True,
                separators=(",", ":"),
            )
            plan["digest"] = hashlib.sha256(payload.encode()).hexdigest()
        return plan

    def belay_preview_customer_correction(self, expected_partner_id, replacement_partner_id):
        """Preview a synthetic correction using Odoo's live CRM and sale models."""
        orders, replacement, decision = self._belay_correction_scope(
            expected_partner_id, replacement_partner_id
        )
        return self._belay_correction_plan(orders, replacement, decision)

    def belay_request_customer_correction(
        self, expected_partner_id, replacement_partner_id, preview_digest
    ):
        """Store the exact current preview and pass it to an independent reviewer."""
        orders, replacement, decision = self._belay_correction_scope(
            expected_partner_id, replacement_partner_id
        )
        plan = self._belay_correction_plan(orders, replacement, decision)
        if not plan["digest"] or preview_digest != plan["digest"]:
            raise UserError(self.env._("The current correction requires a new preview."))
        requests = self.env["belay.crm.correction.request"]
        previous = requests.search(
            [
                ("decision_id", "=", decision.id),
                ("replacement_id", "=", replacement.id),
                ("create_uid", "=", self.env.uid),
                ("state", "in", ["pending", "approved"]),
            ]
        ).filtered(lambda request: request.plan["digest"] == preview_digest)
        if previous:
            return previous[0].id
        request = requests._belay_create_record(
            {
                "company_id": self.company_id.id,
                "decision_id": decision.id,
                "replacement_id": replacement.id,
                "plan": plan,
                "state": "pending",
            }
        )
        return request.id

    def _belay_revalidate_preview(
        self, expected_partner_id, replacement_partner_id, preview_digest
    ):
        orders, replacement, decision = self._belay_correction_scope(
            expected_partner_id, replacement_partner_id
        )
        plan = self._belay_correction_plan(orders, replacement, decision)
        if not plan["digest"] or preview_digest != plan["digest"]:
            raise UserError(self.env._("The current correction requires a new preview."))
        return orders, replacement, plan

    def _belay_execute_approved_correction(
        self, expected_partner_id, replacement_partner_id, preview_digest
    ):
        """Revalidate the preview under locks and verify the resulting business state."""
        orders, replacement, plan = self._belay_revalidate_preview(
            expected_partner_id, replacement_partner_id, preview_digest
        )
        with self.env.cr.savepoint():
            observed = self._belay_change_customer(orders, replacement)
            if observed != plan["after"]:
                raise UserError(self.env._("The corrected quotation differs from the preview."))
        return plan
