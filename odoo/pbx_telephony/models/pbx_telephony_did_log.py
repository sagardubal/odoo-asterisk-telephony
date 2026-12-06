# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import fields, models

STATES = [("active", "Active"), ("flagged", "Flagged"), ("retired", "Retired")]


class PbxTelephonyDidLog(models.Model):
    """Append-only compliance log: caller-ID switches and DID flag changes.

    Rows are created by server code only (sudo); nobody gets write/unlink
    rights through the UI.
    """

    _name = "pbx.telephony.did.log"
    _description = "Telephony DID / Caller-ID Log"
    _order = "date desc, id desc"

    date = fields.Datetime(default=fields.Datetime.now, required=True, index=True)
    user_id = fields.Many2one(
        "res.users",
        "Done By",
        default=lambda self: self.env.user,
        required=True,
        index=True,
    )
    event = fields.Selection(
        [
            ("switch", "Caller ID switched"),
            ("default", "Default caller ID changed"),
            ("flag", "Flagged"),
            ("retire", "Retired"),
            ("reactivate", "Reactivated"),
            ("reassign", "Reassigned"),
        ],
        required=True,
        index=True,
    )
    did_id = fields.Many2one("pbx.telephony.did", "DID", index=True, ondelete="set null")
    from_did_id = fields.Many2one(
        "pbx.telephony.did", "Previous DID", ondelete="set null"
    )
    reason = fields.Text(required=True)
    old_state = fields.Selection(STATES)
    new_state = fields.Selection(STATES)
    phone = fields.Char("Customer Number", help="Optional: the call this switch was for.")
    used_date = fields.Datetime(
        "Used On", help="Caller-ID switches apply to one call: when it was placed."
    )
