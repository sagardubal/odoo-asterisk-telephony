# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools.phone import normalize_phone


class PbxTelephonySetOwnerWizard(models.TransientModel):
    """Manager correction: make one employee the owner of a customer's numbers."""

    _name = "pbx.telephony.set_owner.wizard"
    _description = "Set Customer Call Owner"

    partner_id = fields.Many2one("res.partner", "Customer")
    phones = fields.Char(
        required=True,
        help="Customer numbers (comma separated). Filled from the customer or the "
        "selected ownership rows.",
    )
    user_id = fields.Many2one("res.users", "New Owner", required=True,
                              domain=[("share", "=", False)])
    release_others = fields.Boolean(
        "Release other owners", default=True,
        help="Archive the other employees' ownership of these numbers, so the call "
        "goes to the new owner even if their team has a higher priority.",
    )
    reason = fields.Char(required=True, default=lambda self: _("Manual correction"))

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        ctx = self.env.context
        phones = []
        if ctx.get("active_model") == "res.partner" and ctx.get("active_id"):
            partner = self.env["res.partner"].browse(ctx["active_id"])
            res["partner_id"] = partner.id
            phones = [partner.pbx_phone_norm, partner.pbx_mobile_norm]
        elif ctx.get("active_model") == "pbx.telephony.affinity" and ctx.get("active_ids"):
            affs = self.env["pbx.telephony.affinity"].browse(ctx["active_ids"])
            phones = affs.mapped("phone")
            res["partner_id"] = affs.partner_id[:1].id
        res["phones"] = ", ".join(dict.fromkeys(p for p in phones if p))
        return res

    def action_confirm(self):
        self.ensure_one()
        numbers = [normalize_phone(p, self.env) for p in (self.phones or "").split(",")]
        numbers = [n for n in dict.fromkeys(numbers) if n]
        if not numbers:
            raise UserError(_("No valid phone number."))
        Aff = self.env["pbx.telephony.affinity"].sudo().with_context(active_test=False)
        now = fields.Datetime.now()
        for number in numbers:
            if self.release_others:
                Aff.search([("phone", "=", number), ("user_id", "!=", self.user_id.id)]).write(
                    {"active": False}
                )
            aff = Aff._pbx_touch(number, self.user_id, now, "manual",
                                  partner=self.partner_id or None)
            aff.write({"last_contact": now, "last_direction": "manual", "active": True})
        if self.partner_id:
            self.partner_id._message_log(
                body=_("Call owner set to %(user)s for %(numbers)s: %(reason)s",
                       user=self.user_id.name, numbers=", ".join(numbers), reason=self.reason)
            )
        return {"type": "ir.actions.act_window_close"}
