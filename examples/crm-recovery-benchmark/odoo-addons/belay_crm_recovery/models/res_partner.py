"""Perform guarded contact changes within one Odoo request and transaction."""

import re

from odoo import api, models
from odoo.exceptions import UserError
from odoo.tools import SQL

_BENCHMARK_REF = re.compile(r"BELAYBENCH-[0-9a-f]{32}-[A-Z0-9]+")


class ResPartner(models.Model):
    _inherit = "res.partner"

    @api.model
    def _belay_check_ref(self, ref):
        if self.env.cr.dbname != "belay_crm_benchmark" or not _BENCHMARK_REF.fullmatch(ref):
            raise UserError(self.env._("Belay recovery requires a synthetic contact in the lab."))

    def _belay_lock(self, operation, ref):
        self.ensure_one()
        self._belay_check_ref(ref)
        self.check_access("read")
        self.check_access(operation)
        partner = self.try_lock_for_update()
        if not partner or partner.ref != ref:
            raise UserError(self.env._("The contact is locked or its reference changed."))
        return partner

    def _belay_version(self):
        self.flush_recordset()
        return self.env.execute_query(
            SQL("SELECT xmin::text FROM res_partner WHERE id = %s", self.id)
        )[0][0]

    @api.model
    def belay_create_lab_contact(self, ref, name, email):
        """Create a synthetic row and return its version from that same transaction."""
        self._belay_check_ref(ref)
        partner = self.create({"ref": ref, "name": name, "email": email})
        return {"version": partner._belay_version()}

    def belay_update_lab_email(self, ref, email):
        """Remember the previous email under the same row lock as the update."""
        partner = self._belay_lock("write", ref)
        previous = partner.email
        partner.write({"email": email})
        return {"previous_email": previous}

    def belay_restore_lab_email(self, ref, expected_email, previous_email):
        """Restore the previous email only if the expected email still exists."""
        partner = self._belay_lock("write", ref)
        if partner.email != expected_email:
            raise UserError(self.env._("The contact email changed after import."))
        return partner.write({"email": previous_email})

    def belay_remove_lab_contact(self, ref, expected_version):
        """Remove a new synthetic row only while its creation version matches."""
        partner = self._belay_lock("unlink", ref)
        if partner._belay_version() != expected_version:
            raise UserError(self.env._("The imported contact changed after creation."))
        return partner.unlink()
