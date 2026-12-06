# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Map extensions to Odoo users after a sync from FreePBX.

Suggestions, best first: the user's PBX Extension, the user's browser
phone login, a phone device with that number, then the name ("Kim" on
desk 139 is part of "Kim Sample"). Shared desks ("Grace & Erin &
Fiona") and ambiguous names get no suggestion: a shared desk belongs to
nobody in particular, its people reach it through their devices / browser
extensions. The manager ticks each row to confirm; confirming links the
extension, which sets the user's PBX Extension (desk) or browser login.
"""

from odoo import _, api, fields, models


class PbxExtensionMapWizard(models.TransientModel):
    _name = "pbx.telephony.extension.map.wizard"
    _description = "Map Extensions to Users"

    line_ids = fields.One2many("pbx.telephony.extension.map.line", "wizard_id")
    show_all = fields.Boolean("Show extensions without a suggestion")

    def _pbx_fill(self, extensions):
        self.ensure_one()
        users = self.env["res.users"].sudo().search([("share", "=", False)])
        lines = []
        for ext in extensions.sorted("number"):
            user, score, reason = ext._pbx_user_suggestion(users)
            lines.append((0, 0, {
                "extension_id": ext.id,
                "user_id": user.id or False,
                "score": score,
                "reason": reason or _("No suggestion"),
                "confirm": False,
            }))
        self.line_ids = lines

    def action_apply(self):
        self.ensure_one()
        self.env["pbx.telephony.extension"]._pbx_check_manager()
        Audit = self.env["pbx.telephony.audit"]
        done = 0
        for line in self.line_ids.filtered(lambda ln: ln.confirm and ln.user_id):
            ext = line.extension_id
            if ext.user_id == line.user_id:
                continue
            ext.user_id = line.user_id  # also sets the user's extension / browser login
            Audit._pbx_log("map", _("Mapped to %s", line.user_id.name), extension=ext,
                            user=line.user_id, new=line.reason)
            done += 1
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {"title": _("Telephony"), "type": "success",
                       "message": _("%s extension(s) linked to their users.", done),
                       "next": {"type": "ir.actions.act_window_close"}},
        }


class PbxExtensionMapLine(models.TransientModel):
    _name = "pbx.telephony.extension.map.line"
    _description = "Map Extensions to Users: line"
    _order = "score desc, id"

    wizard_id = fields.Many2one("pbx.telephony.extension.map.wizard", required=True,
                                ondelete="cascade")
    extension_id = fields.Many2one("pbx.telephony.extension", required=True, readonly=True)
    number = fields.Char(related="extension_id.number")
    pbx_name = fields.Char(related="extension_id.pbx_name", string="Name on FreePBX")
    kind = fields.Selection(related="extension_id.kind")
    user_id = fields.Many2one("res.users", "Odoo User", domain=[("share", "=", False)])
    current_extension = fields.Char(related="user_id.pbx_extension", string="User's extension now")
    score = fields.Integer(readonly=True)
    reason = fields.Char(readonly=True)
    confirm = fields.Boolean("Link")

    @api.onchange("user_id")
    def _onchange_user_id(self):
        if self.user_id:
            self.confirm = True
