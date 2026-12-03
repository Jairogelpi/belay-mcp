"""Store causal receipts and correction approvals under Odoo's normal ACLs."""

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError


class BelayWorkflowRecord(models.AbstractModel):
    _name = "belay.crm.workflow.record"
    _description = "Protected Belay Workflow Record"

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._("Use a Belay workflow action to create this record."))

    def write(self, vals):
        raise AccessError(self.env._("Use a Belay workflow action to change this record."))

    @api.ondelete(at_uninstall=False)
    def _unlink_except_belay_workflow(self):
        raise AccessError(self.env._("Belay workflow records are retained for audit."))

    @api.model
    def _belay_create_record(self, values):
        # Bypass only this model's public dispatcher. ORM permissions still apply.
        records = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        return super(BelayWorkflowRecord, records).create([values])

    def _belay_write_record(self, values):
        return super().write(values)


class BelayDecisionReceipt(models.Model):
    _name = "belay.crm.decision.receipt"
    _inherit = "belay.crm.workflow.record"
    _description = "Belay CRM Decision Receipt"
    _rec_name = "reference"

    reference = fields.Char(required=True, readonly=True)
    company_id = fields.Many2one("res.company", required=True, readonly=True)
    lead_id = fields.Many2one("crm.lead", required=True, readonly=True, ondelete="restrict")
    partner_id = fields.Many2one("res.partner", required=True, readonly=True, ondelete="restrict")
    decision_id = fields.Many2one("belay.crm.decision.receipt", readonly=True, ondelete="restrict")
    order_id = fields.Many2one("sale.order", readonly=True, ondelete="restrict")

    _unique_reference = models.Constraint("UNIQUE(reference)", "The effect is already recorded.")


class BelayCorrectionRequest(models.Model):
    _name = "belay.crm.correction.request"
    _inherit = "belay.crm.workflow.record"
    _description = "Belay CRM Correction Request"

    company_id = fields.Many2one("res.company", required=True, readonly=True)
    decision_id = fields.Many2one(
        "belay.crm.decision.receipt", required=True, readonly=True, ondelete="restrict"
    )
    lead_id = fields.Many2one(
        related="decision_id.lead_id", string="Opportunity", store=True, index=True
    )
    original_partner_id = fields.Many2one(
        related="decision_id.partner_id", string="Original customer"
    )
    replacement_id = fields.Many2one(
        "res.partner", string="Proposed customer", required=True, readonly=True, ondelete="restrict"
    )
    plan = fields.Json(required=True, readonly=True)
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("approved", "Approved"),
            ("rejected", "Rejected"),
            ("applied", "Applied"),
        ],
        required=True,
        default="pending",
        readonly=True,
    )
    reviewer_id = fields.Many2one("res.users", readonly=True)
    reviewed_at = fields.Datetime(readonly=True)
    applied_at = fields.Datetime(readonly=True)

    def _belay_lock_request(self):
        self.ensure_one()
        self.check_access("write")
        if not self.try_lock_for_update():
            raise UserError(self.env._("The correction request is being processed."))

    def belay_review(self, approve, preview_digest):
        self._belay_lock_request()
        if (
            self.create_uid == self.env.user
            or not self.env.user.has_group("belay_decision_correction.group_correction_reviewer")
        ):
            raise AccessError(self.env._("An independent Belay reviewer must review the request."))
        if self.state != "pending" or type(approve) is not bool:
            raise UserError(self.env._("Only a pending correction can receive a review decision."))
        if preview_digest != self.plan["digest"]:
            raise UserError(self.env._("Review the exact preview stored on this request."))
        if approve:
            lead = self.lead_id.with_user(self.create_uid).with_context(
                {}, allowed_company_ids=self.company_id.ids
            )
            lead._belay_revalidate_preview(
                self.original_partner_id.id, self.replacement_id.id, preview_digest
            )
        self._belay_write_record(
            {
                "state": "approved" if approve else "rejected",
                "reviewer_id": self.env.uid,
                "reviewed_at": fields.Datetime.now(),
            }
        )
        return self.state

    def belay_execute(self):
        self._belay_lock_request()
        if self.create_uid != self.env.user:
            raise AccessError(self.env._("Only the requesting account can apply this correction."))
        if self.state == "applied":
            return self.plan
        if self.state != "approved" or not self.reviewer_id or self.reviewer_id == self.create_uid:
            raise UserError(self.env._("The correction needs independent approval."))
        decision = self.decision_id
        with self.env.cr.savepoint():
            result = decision.lead_id._belay_execute_approved_correction(
                decision.partner_id.id, self.replacement_id.id, self.plan["digest"]
            )
            self._belay_write_record({"state": "applied", "applied_at": fields.Datetime.now()})
        return result
