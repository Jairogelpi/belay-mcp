"""Native Odoo views for the recorded correction workflow."""

from typing import ClassVar

from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_amount


class BelayCorrectionDisplay(models.AbstractModel):
    _name = "belay.crm.correction.display"
    _description = "Belay Correction Preview Display"

    plan = fields.Json(readonly=True)
    preview_html = fields.Html(compute="_compute_preview_html", readonly=True)

    def _record_label(self, model, record_id):
        if not record_id:
            return self.env._("None")
        record = self.env[model].browse(record_id).exists()
        if record and record.has_access("read"):
            return record.display_name
        return f"#{record_id}"

    def _preview_money(self, amount, currency_id):
        currency = self.env["res.currency"].browse(currency_id).exists()
        if currency and currency.has_access("read"):
            return format_amount(self.env, amount, currency)
        return str(amount)

    def _preview_order(self, before, after):
        rows = [
            (
                label,
                self._record_label(model, before[field]),
                self._record_label(model, after[field]),
            )
            for label, model, field in (
                (self.env._("Pricelist"), "product.pricelist", "pricelist_id"),
                (self.env._("Fiscal position"), "account.fiscal.position", "fiscal_position_id"),
                (self.env._("Invoice address"), "res.partner", "invoice_address_id"),
                (self.env._("Delivery address"), "res.partner", "shipping_address_id"),
                (self.env._("Payment terms"), "account.payment.term", "payment_term_id"),
            )
            if before[field] != after[field]
        ]
        rows.extend(
            (
                label,
                self._preview_money(before[field], before["currency_id"]),
                self._preview_money(after[field], after["currency_id"]),
            )
            for label, field in (
                (self.env._("Subtotal"), "untaxed"),
                (self.env._("Tax"), "tax"),
                (self.env._("Total"), "total"),
            )
        )
        lines_after = {line["id"]: line for line in after["lines"]}
        for line in before["lines"]:
            changed = lines_after[line["id"]]
            product = self._record_label("product.product", line["product_id"])
            rows.extend(
                [
                    (
                        self.env._("%s · Unit price", product),
                        self._preview_money(line["price"], before["currency_id"]),
                        self._preview_money(changed["price"], after["currency_id"]),
                    ),
                    (
                        self.env._("%s · Discount", product),
                        f'{line["discount"]:g}%',
                        f'{changed["discount"]:g}%',
                    ),
                ]
            )
        return Markup(
            '<h4 class="mt-3">{}</h4>'
            '<table class="table table-sm"><thead><tr>'
            '<th scope="col">{}</th><th scope="col">{}</th><th scope="col">{}</th>'
            '</tr></thead><tbody>{}</tbody></table>'
        ).format(
            self.env._("Quotation %s", self._record_label("sale.order", before["id"])),
            self.env._("Field"),
            self.env._("Before"),
            self.env._("After"),
            Markup("").join(
                Markup('<tr><th scope="row">{}</th><td>{}</td><td>{}</td></tr>').format(*row)
                for row in rows
            ),
        )

    def _preview_blockers(self, blockers):
        reasons = {
            "traced_quotation_detached": self.env._(
                "A quotation from this decision is no longer linked to the opportunity."
            ),
            "no_linked_quotations": self.env._("There are no linked quotations to correct."),
            "unattributed": self.env._("The quotation is outside the recorded decision."),
            "not_draft": self.env._("Only unlocked draft quotations can be corrected."),
            "different_customer": self.env._("The quotation has a different customer."),
            "special_or_manually_priced_line": self.env._(
                "The quotation contains a special line or a manually set price."
            ),
        }
        entries = []
        for blocker in blockers:
            reason = reasons.get(blocker["reason"], self.env._("A linked record requires review."))
            if blocker.get("order_id"):
                name = self._record_label("sale.order", blocker["order_id"])
                reason = self.env._("Quotation %(name)s. %(reason)s", name=name, reason=reason)
            entries.append(Markup("<li>{}</li>").format(reason))
        return Markup(
            '<div class="alert alert-warning"><strong>{}</strong><ul class="mb-0">{}</ul></div>'
        ).format(
            self.env._("Review the linked quotations before requesting a correction."),
            Markup("").join(entries),
        )

    @api.depends("plan")
    @api.depends_context("uid", "lang", "company")
    def _compute_preview_html(self):
        for record in self:
            plan = record.plan
            if not plan:
                record.preview_html = False
            elif plan["blockers"]:
                record.preview_html = record._preview_blockers(plan["blockers"])
            else:
                after = {order["id"]: order for order in plan["after"]["orders"]}
                record.preview_html = Markup("").join(
                    record._preview_order(order, after[order["id"]])
                    for order in plan["before"]["orders"]
                )


class BelayCorrectionRequestUI(models.Model):
    _name = "belay.crm.correction.request"
    _inherit: ClassVar = ["belay.crm.correction.request", "belay.crm.correction.display"]

    can_review = fields.Boolean(compute="_compute_ui_actions")
    can_apply = fields.Boolean(compute="_compute_ui_actions")

    @api.depends("state", "create_uid")
    @api.depends_context("uid")
    def _compute_ui_actions(self):
        reviewer = self.env.user.has_group("belay_decision_correction.group_correction_reviewer")
        for request in self:
            requester = request.create_uid == self.env.user
            request.can_review = request.state == "pending" and reviewer and not requester
            request.can_apply = request.state == "approved" and requester

    def action_approve_preview(self):
        self.ensure_one()
        self.belay_review(True, self.plan["digest"])
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_reject_preview(self):
        self.ensure_one()
        self.belay_review(False, self.plan["digest"])
        return {"type": "ir.actions.client", "tag": "soft_reload"}

    def action_apply_preview(self):
        self.ensure_one()
        self.belay_execute()
        return {
            "type": "ir.actions.act_window",
            "res_model": "crm.lead",
            "res_id": self.lead_id.id,
            "views": [(False, "form")],
            "target": "current",
        }


class BelayCorrectionPreview(models.TransientModel):
    _name = "belay.crm.correction.preview"
    _inherit = "belay.crm.correction.display"
    _description = "Preview a Belay Customer Correction"

    lead_id = fields.Many2one(
        "crm.lead", string="Opportunity", required=True, readonly=True, ondelete="cascade"
    )
    lead_reference = fields.Char(related="lead_id.name")
    original_partner_id = fields.Many2one(related="lead_id.partner_id", string="Original customer")
    replacement_id = fields.Many2one("res.partner", required=True, string="Proposed customer")
    can_submit = fields.Boolean(compute="_compute_can_submit")

    @api.depends("plan", "replacement_id")
    def _compute_can_submit(self):
        for preview in self:
            plan = preview.plan
            preview.can_submit = bool(
                plan and plan["digest"] and plan["after"]["partner_id"] == preview.replacement_id.id
            )

    @api.onchange("replacement_id")
    def _clear_preview(self):
        self.plan = False

    def action_preview(self):
        self.ensure_one()
        self.plan = self.lead_id.belay_preview_customer_correction(
            self.original_partner_id.id, self.replacement_id.id
        )
        action = self.lead_id.action_belay_prepare_correction()
        action["res_id"] = self.id
        return action

    def action_submit(self):
        self.ensure_one()
        if not self.can_submit:
            raise UserError(self.env._("Prepare a current preview before requesting review."))
        request_id = self.lead_id.belay_request_customer_correction(
            self.plan["before"]["partner_id"], self.replacement_id.id, self.plan["digest"]
        )
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Customer correction"),
            "res_model": "belay.crm.correction.request",
            "res_id": request_id,
            "views": [(False, "form")],
            "target": "current",
        }
