# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Add one phone device to a user (extension form, user form, Users & Phones).

Devices belong to Odoo users because routing is per user. A person
without an Odoo login has no devices: their extension rings through
FreePBX directly.
"""

import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.pbx_telephony_device import KINDS


class PbxDeviceWizard(models.TransientModel):
    _name = "pbx.telephony.device.wizard"
    _description = "Add Phone Device"

    user_id = fields.Many2one("res.users", "Owner", required=True, domain=[("share", "=", False)])
    kind = fields.Selection(KINDS, "Type", required=True, default="desk")
    number = fields.Char(required=True, help="Number of the device, e.g. 139, 339, 99136.")
    ring_inbound = fields.Boolean("Ring on inbound", default=True)
    primary = fields.Boolean("Primary device",
                             help="Incoming calls ring this device alone first, then the others.")
    use_for_c2c = fields.Boolean("Use for click-to-call",
                                 help="Clicking a number in Odoo rings this device first.")
    set_call_using_desk = fields.Boolean("Switch 'Call using' to desk phone", default=True)

    @api.model
    def _pbx_open(self, user=None, number=None, kind=None):
        ctx = {}
        if user:
            ctx["default_user_id"] = user.id
        if number:
            ctx["default_number"] = number
        if kind:
            ctx["default_kind"] = kind
        return {"type": "ir.actions.act_window", "name": _("Add phone device"),
                "res_model": self._name, "view_mode": "form", "target": "new", "context": ctx}

    @api.onchange("kind")
    def _onchange_kind(self):
        if self.kind == "browser":
            self.use_for_c2c = False

    def action_add(self):
        self.ensure_one()
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        number = (self.number or "").strip()
        if not re.match(r"^\d{2,8}$", number):
            raise UserError(_("Device numbers are 2 to 8 digits."))
        if self.use_for_c2c and self.kind == "browser":
            raise UserError(_("A browser phone cannot be the click-to-call device."))
        if self.primary and not self.ring_inbound:
            raise UserError(_("The primary device must ring on inbound calls."))
        Device = self.env["pbx.telephony.device"].sudo().with_context(active_test=False)
        existing = Device.search([("extension", "=", number), ("kind", "=", self.kind)], limit=1)
        if existing and existing.active:
            raise UserError(_("%(device)s already belongs to %(user)s.", device=existing.name,
                              user=existing.user_id.name))
        if existing:  # archived (e.g. a leaver's): reuse it for the new owner
            existing.write({"active": True, "user_id": self.user_id.id,
                            "ring_inbound": self.ring_inbound})
            device = existing
        else:
            device = Device.create({"user_id": self.user_id.id, "kind": self.kind,
                                    "extension": number, "ring_inbound": self.ring_inbound})
        vals = {}
        if self.primary:
            vals["pbx_primary_device_id"] = device.id
        if self.use_for_c2c:
            vals["pbx_c2c_device_id"] = device.id
            if self.set_call_using_desk:
                vals["pbx_call_using"] = "desk"
        if vals:
            self.user_id.sudo().write(vals)
        flags = [f for f, on in ((_("primary"), self.primary), (_("click-to-call"), self.use_for_c2c)) if on]
        self.env["pbx.telephony.audit"]._pbx_log(
            "device", _("Device %(device)s added for %(user)s%(flags)s", device=device.name,
                        user=self.user_id.name, flags=f" ({', '.join(flags)})" if flags else ""),
            extension=device.extension_id or None, user=self.user_id)
        return {"type": "ir.actions.act_window_close"}
