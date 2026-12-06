# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Explicit phone devices per user.

FreePBX Follow Me alone cannot express 'Alice = desk 139 + analog 339 +
browser 99136' or 'Hank = browser 119 only', so each user can list
their devices here. The router rings exactly the devices marked
"Ring on inbound"; click-to-call rings the chosen device first.
Users without devices keep the old behaviour (ring the desk extension
through FreePBX Follow Me).

the devices of a Phone User (pbx.telephony.person) are kept
in line with the person's four IDs automatically (``person_id`` /
``person_slot``). Devices without a slot are "other devices": kept as they
are. A shared desk (e.g. 117) may be a device of several users, so the
number is unique per (number, type, user) instead of per (number, type).
"""

import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

KINDS = [
    ("browser", "Odoo browser phone"),
    ("desk", "Desk IP phone"),
    ("analog", "Analog desk via Matrix"),
    ("fxs", "Analog via FXS gateway"),
    ("app", "Mobile app"),
]
DEFAULT_TEMPLATES = {
    # [ring-device] (our dialplan snippet): ring ALL registrations of
    # the PJSIP extension, no Follow Me / voicemail / call forward.
    # FreePBX 17 has no from-queue-exten-only context.
    "pjsip": "Local/{ext}@ring-device/n",
    # Matrix analog ports are not FreePBX extensions: go out through the
    # normal routing (Matrix-Analog 3XX route)
    "analog": "Local/{ext}@from-internal/n",
}
SAFE_DIAL = re.compile(r"^[A-Za-z0-9/@_.\-]+$")


class PbxTelephonyDevice(models.Model):
    _name = "pbx.telephony.device"
    _description = "Phone Device"
    _order = "user_id, sequence, id"

    user_id = fields.Many2one("res.users", required=True, index=True, ondelete="cascade",
                              domain=[("share", "=", False)])
    kind = fields.Selection(KINDS, required=True, default="desk")
    extension = fields.Char(required=True, index=True,
                            help="Number of the device on FreePBX/Matrix, e.g. 139, 339, 99136.")
    ring_inbound = fields.Boolean("Ring on inbound", default=True)
    dial_override = fields.Char(
        "Dial String",
        help="Advanced: exact Asterisk dial string, e.g. PJSIP/119. Empty = derived "
        "from the device type (Settings > Telephony).",
    )
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    name = fields.Char(compute="_compute_name", store=True)
    # the PBX extension with the same number (set automatically)
    extension_id = fields.Many2one("pbx.telephony.extension", "PBX Extension",
                                   index="btree_not_null", ondelete="set null", readonly=True)
    # maintained from the Phone User's IDs (empty = an "other" device)
    person_id = fields.Many2one("pbx.telephony.person", "Phone User", index="btree_not_null",
                                ondelete="set null", readonly=True)
    person_slot = fields.Selection(
        [("analog", "Analog phone"), ("voip", "VoIP phone"), ("linphone", "Linphone"),
         ("odoo", "Odoo phone")], "From ID", readonly=True,
        help="The Phone User ID this device is kept in line with.")

    _sql_constraints = [
        ("ext_kind_uniq", "unique(extension, kind, user_id)",
         "This user already has this device."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        devices = super().create(vals_list)
        devices._pbx_link_extension()
        return devices

    def write(self, vals):
        res = super().write(vals)
        if "extension" in vals:
            self._pbx_link_extension()
        return res

    def _pbx_link_extension(self):
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(active_test=False)
        for dev in self:
            ext = Ext.search([("number", "=", dev.extension)], limit=1)
            if dev.extension_id != ext:
                dev.sudo().extension_id = ext

    @api.depends("kind", "extension", "user_id.name")
    def _compute_name(self):
        labels = dict(KINDS)
        for dev in self:
            dev.name = f"{labels.get(dev.kind, '')} {dev.extension or ''}".strip()

    @api.constrains("extension", "dial_override")
    def _check_values(self):
        for dev in self:
            if not (dev.extension or "").isdigit():
                raise ValidationError(_("Device number must be digits only."))
            if dev.dial_override and not SAFE_DIAL.match(dev.dial_override):
                raise ValidationError(_("Dial string contains characters that are not allowed."))

    @api.model
    def _templates(self):
        icp = self.env["ir.config_parameter"].sudo()
        return {
            "pjsip": icp.get_param("pbx_telephony.dial_pjsip") or DEFAULT_TEMPLATES["pjsip"],
            "analog": icp.get_param("pbx_telephony.dial_analog") or DEFAULT_TEMPLATES["analog"],
        }

    def _dial_string(self, templates=None):
        self.ensure_one()
        if self.dial_override:
            return self.dial_override
        templates = templates or self._templates()
        tpl = templates["analog"] if self.kind == "analog" else templates["pjsip"]
        target = tpl.replace("{ext}", self.extension)
        return target if SAFE_DIAL.match(target) else ""

    @api.model
    def _find_user(self, ext):
        ext = (ext or "").strip()
        if not ext:
            return self.env["res.users"]
        devs = self.sudo().search([("extension", "=", ext), ("user_id.active", "=", True)])
        # a shared desk rung for several users says nothing about who called:
        # the caller then falls back to the PBX Extension lookup, as before
        return devs.user_id if len(devs.user_id) == 1 else self.env["res.users"]
