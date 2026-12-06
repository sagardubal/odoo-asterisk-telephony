# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models


class PbxTelephonyDidStateWizard(models.TransientModel):
    _name = "pbx.telephony.did.state.wizard"
    _description = "Flag / retire / reactivate DIDs (with reason)"

    did_ids = fields.Many2many("pbx.telephony.did", string="DIDs", required=True)
    new_state = fields.Selection(
        [("active", "Active"), ("flagged", "Flagged"), ("retired", "Retired")],
        required=True,
    )
    reason = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        self.did_ids._pbx_set_state(self.new_state, self.reason)
        return {"type": "ir.actions.act_window_close"}
