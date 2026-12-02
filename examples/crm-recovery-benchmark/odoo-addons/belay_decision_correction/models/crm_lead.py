"""Reconcile a synthetic opportunity and its native Odoo quotations."""

import hashlib
import json
import re
from contextlib import closing

from odoo import models
from odoo.exceptions import UserError
from odoo.tools import SQL

_LAB_REFERENCE = re.compile(r"BELAYDECISION-[0-9a-f]{32}")


class CrmLead(models.Model):
    _inherit = "crm.lead"

    def _belay_correction_scope(self, expected_partner_id, replacement_partner_id):
        self.ensure_one()
        if self.env.cr.dbname != "belay_crm_benchmark":
            raise UserError(self.env._("Decision correction is restricted to the disposable lab."))
        self._belay_correction_lock(self)
        if self.type != "opportunity" or not _LAB_REFERENCE.fullmatch(self.name or ""):
            raise UserError(self.env._("Select a synthetic lab opportunity."))
        if not self.partner_id or self.partner_id.id != expected_partner_id:
            raise UserError(self.env._("The opportunity customer changed before correction."))
        replacement = self.env["res.partner"].browse(replacement_partner_id).exists()
        if len(replacement) != 1 or replacement == self.partner_id:
            raise UserError(self.env._("Select a different synthetic customer."))
        partners = self.partner_id | replacement
        partners.check_access("read")
        for partner in partners:
            if (
                not re.fullmatch(rf"{self.name}-[A-Z0-9]+", partner.ref or "")
                or not partner.active
                or (partner.company_id and partner.company_id != self.company_id)
            ):
                raise UserError(self.env._("Both customers must belong to this lab decision."))

        # Find every linked row before applying record rules. A hidden quotation or
        # line must make the whole operation fail its access check.
        order_ids = self.env.execute_query(
            SQL("SELECT id FROM sale_order WHERE opportunity_id = %s ORDER BY id", self.id)
        )
        orders = self.env["sale.order"].browse([row[0] for row in order_ids])
        self._belay_correction_lock(orders)
        if orders:
            line_ids = self.env.execute_query(
                SQL(
                    "SELECT id FROM sale_order_line WHERE order_id IN %s ORDER BY id",
                    tuple(orders.ids),
                )
            )
            self._belay_correction_lock(
                self.env["sale.order.line"].browse([row[0] for row in line_ids])
            )
        return orders, replacement

    def _belay_correction_lock(self, records):
        if records:
            records.check_access("read")
            records.check_access("write")
            if records.try_lock_for_update() != records:
                raise UserError(self.env._("A linked record is being edited. Preview again."))

    def _belay_correction_blockers(self, orders):
        if not orders:
            return [{"reason": "no_linked_quotations"}]
        blockers = []
        for order in orders:
            reason = None
            if order.origin != self.name or order.company_id != self.company_id:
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

    def _belay_correction_plan(self, orders, replacement):
        plan = {
            "before": self._belay_correction_snapshot(orders),
            "after": None,
            "blockers": self._belay_correction_blockers(orders),
            "digest": None,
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
        orders, replacement = self._belay_correction_scope(
            expected_partner_id, replacement_partner_id
        )
        return self._belay_correction_plan(orders, replacement)

    def belay_apply_customer_correction(
        self, expected_partner_id, replacement_partner_id, preview_digest
    ):
        """Revalidate the preview under locks and verify the resulting business state."""
        orders, replacement = self._belay_correction_scope(
            expected_partner_id, replacement_partner_id
        )
        plan = self._belay_correction_plan(orders, replacement)
        if not plan["digest"] or preview_digest != plan["digest"]:
            raise UserError(self.env._("The current correction requires a new preview."))
        with self.env.cr.savepoint():
            observed = self._belay_change_customer(orders, replacement)
            if observed != plan["after"]:
                raise UserError(self.env._("The corrected quotation differs from the preview."))
        return plan
