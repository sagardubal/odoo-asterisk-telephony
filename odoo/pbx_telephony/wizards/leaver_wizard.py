# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Someone leaves: phones off, customers handed over, all in one go.

1. Their extensions are disabled on FreePBX (number kept reserved) or
   deleted there.
2. All Linphone setup links of those extensions are revoked.
3. Their phone devices are archived.
4. Their VOIP tab (browser login, password), PBX Extension, "Call using",
   click-to-call and primary device are cleared.
5. The Reassign Portfolio step: customers, dedicated DIDs and caller-ID
   pool go to a colleague, or are released.
Every step is in the change log.
"""

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PbxLeaverWizard(models.TransientModel):
    _name = "pbx.telephony.leaver.wizard"
    _description = "Telephony: Leaver"

    user_id = fields.Many2one("res.users", "Person leaving", domain=[("share", "=", False)])
    # opened from a Phone User, who is archived at the end
    person_id = fields.Many2one("pbx.telephony.person", "Phone User")
    extension_ids = fields.Many2many("pbx.telephony.extension", string="Extensions")
    pbx_action = fields.Selection(
        [("disable", "Disable (keep the number reserved)"),
         ("delete", "Delete on FreePBX"),
         ("none", "Leave FreePBX as it is")],
        "On FreePBX", default="disable", required=True)
    archive_devices = fields.Boolean("Archive their phone devices", default=True)
    clear_voip = fields.Boolean("Clear their phone settings in Odoo", default=True,
                                help="Browser phone login and password, PBX Extension, "
                                "Call using, click-to-call and primary device.")
    portfolio = fields.Selection(
        [("transfer", "Transfer customers to a colleague"),
         ("release", "Release customers (back to DID / team routing)"),
         ("skip", "Do not touch customers")],
        "Customers", default="transfer", required=True)
    to_user_id = fields.Many2one("res.users", "Colleague", domain=[("share", "=", False)])
    release_team_id = fields.Many2one("crm.team", "Team for released DIDs")
    reason = fields.Char(required=True, default=lambda self: _("Employee left"))
    affinity_count = fields.Integer(compute="_compute_counts")
    device_count = fields.Integer(compute="_compute_counts")
    result = fields.Text(readonly=True)
    state = fields.Selection([("form", "Form"), ("done", "Done")], default="form")

    @api.depends("user_id")
    def _compute_counts(self):
        Aff = self.env["pbx.telephony.affinity"].sudo()
        for wiz in self:
            wiz.affinity_count = Aff.search_count([("user_id", "=", wiz.user_id.id)]) if wiz.user_id else 0
            wiz.device_count = len(wiz.user_id.sudo().pbx_device_ids) if wiz.user_id else 0

    @api.onchange("user_id")
    def _onchange_user_id(self):
        if self.user_id:
            self.extension_ids = self.user_id.sudo().pbx_extension_ids
            if not self.release_team_id:
                self.release_team_id = self.user_id.pbx_team_id

    @api.model
    def _pbx_open(self, user=None, extensions=None):
        ctx = {}
        if user:
            ctx["default_user_id"] = user.id
            ctx["default_release_team_id"] = user.pbx_team_id.id or False
        if extensions:
            ctx["default_extension_ids"] = [(6, 0, extensions.ids)]
        if not user:
            ctx["default_portfolio"] = "skip"
        return {"type": "ir.actions.act_window", "name": _("Leaver"), "res_model": self._name,
                "view_mode": "form", "target": "new", "context": ctx}

    def action_confirm(self):
        self.ensure_one()
        Ext = self.env["pbx.telephony.extension"]
        Ext._pbx_check_manager()
        if self.portfolio != "skip" and not self.user_id:
            raise UserError(_("Choose the person leaving, or 'Do not touch customers'."))
        if self.portfolio == "transfer" and not self.to_user_id:
            raise UserError(_("Choose the colleague who takes over the customers."))
        Audit = self.env["pbx.telephony.audit"]
        lines = []
        exts = self.extension_ids
        # 1. FreePBX
        errors = []
        if self.pbx_action == "disable" and exts:
            exts.write({"pbx_enabled": False})
            ok, errors = exts._pbx_push()
            lines.append(_("Disabled on FreePBX: %s", ", ".join(exts.mapped("number"))))
        elif self.pbx_action == "delete" and exts:
            errors = exts._pbx_pbx_delete()
            lines.append(_("Deleted on FreePBX: %s", ", ".join(exts.filtered(lambda e: not e.on_pbx)
                                                              .mapped("number")) or "-"))
        if errors:
            lines.append(_("FreePBX problems: %s", "; ".join(errors)))
        # 2. links
        tokens = exts.sudo().token_ids.filtered(lambda t: not t.revoked)
        tokens._pbx_revoke(_("leaver"))
        if tokens:
            lines.append(_("%s Linphone setup link(s) revoked", len(tokens)))
        # the extensions stay as reserved numbers, no longer the person's
        note = _("%(date)s: %(name)s left (%(reason)s).", date=fields.Date.today(),
                 name=self.user_id.name or ", ".join(exts.mapped("assigned_to")) or "-",
                 reason=self.reason)
        for ext in exts:
            ext.write({"notes": f"{ext.notes}\n{note}" if ext.notes else note})
        user = self.user_id.sudo()
        if user:
            # 3. devices
            if self.archive_devices and user.pbx_device_ids:
                names = ", ".join(user.pbx_device_ids.mapped("name"))
                user.write({"pbx_primary_device_id": False, "pbx_c2c_device_id": False})
                user.pbx_device_ids.write({"active": False})
                lines.append(_("Devices archived: %s", names))
            # 4. VOIP fields
            if self.clear_voip:
                exts.filtered(lambda e: e.user_id == self.user_id).write({"user_id": False})
                user.write({"voip_username": False, "voip_password": False,
                            "pbx_extension": False, "pbx_call_using": "browser",
                            "pbx_c2c_device_id": False, "pbx_primary_device_id": False,
                            "pbx_forward_to_mobile": False})
                lines.append(_("Phone settings cleared for %s", user.name))
            # 5. customers
            if self.portfolio != "skip":
                wiz = self.env["pbx.telephony.reassign.wizard"].create({
                    "from_user_id": user.id,
                    "action": self.portfolio,
                    "to_user_id": self.to_user_id.id or False,
                    "release_team_id": self.release_team_id.id or False,
                    "reason": self.reason,
                })
                count = self.affinity_count
                wiz.action_confirm()
                lines.append(_("%(n)s customer(s) %(what)s", n=count,
                               what=_("transferred to %s", self.to_user_id.name)
                               if self.portfolio == "transfer" else _("released")))
        if self.person_id:
            # archived: no longer the owner of its extensions, its devices
            # are archived and its numbers can be given to someone else
            self.person_id.with_context(pbx_no_push=True).write({"active": False})
            lines.append(_("Phone User %s archived", self.person_id.name))
        Audit._pbx_log("leaver", _("Leaver: %s", self.user_id.name or self.person_id.name
                                    or ", ".join(exts.mapped("number"))),
                        extension=exts[:1] or None, user=self.user_id,
                        new="; ".join(lines)[:250],
                        pbx_result=("error" if errors else "ok") if self.pbx_action != "none" and exts
                        else None,
                        pbx_message="; ".join(errors))
        self.write({"state": "done", "result": "\n".join(lines) or _("Nothing to do.")})
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Leaver")}
