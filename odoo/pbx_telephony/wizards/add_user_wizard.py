# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Add a person to the phone system in one go.

Odoo user or someone without an Odoo login (name, e-mail, mobile);
category; extension number typed by hand (digits, free in Odoo AND on
FreePBX: the connector is asked); options:
  - desk/softphone extension (PJSIP, recording forced, SIP chat, 3 devices)
  - Odoo browser phone (WebRTC, default 99 + extension) that fills the
    user's VOIP tab
  - the user's PBX Extension, and the standard phone devices
Passwords are generated (20 letters/digits). Everything is pushed to
FreePBX in one request; the result is shown, then "Linphone setup".
People without an Odoo login get the desk extension only: devices and
browser phones belong to Odoo users (routing is per user); their
extension rings through FreePBX directly.
"""

import re

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.pbx_telephony_extension import new_secret


class PbxAddUserWizard(models.TransientModel):
    _name = "pbx.telephony.add_user.wizard"
    _description = "Add Phone User"

    mode = fields.Selection([("odoo", "Odoo user"), ("person", "Person without Odoo login")],
                            default="odoo", required=True)
    user_id = fields.Many2one("res.users", "Odoo User", domain=[("share", "=", False)])
    person_name = fields.Char("Name")
    person_email = fields.Char("Email")
    person_mobile = fields.Char("Mobile")
    category_id = fields.Many2one("pbx.telephony.extension.category", "Category")
    number = fields.Char("Extension number", help="Typed by hand, digits only, e.g. 177.")
    create_desk = fields.Boolean("Desk / softphone extension", default=True)
    desk_kind = fields.Selection([("desk", "Desk phone"), ("softphone", "Softphone (Linphone)")],
                                 default="desk", string="Used on")
    create_browser = fields.Boolean("Odoo browser phone", default=True)
    browser_number = fields.Char("Browser phone number",
                                 help="Default 99 + extension, e.g. 99177.")
    set_user_extension = fields.Boolean("Set as the user's PBX extension", default=True)
    add_devices = fields.Boolean("Add the standard phone devices", default=True)
    state = fields.Selection([("form", "Form"), ("done", "Done")], default="form")
    result = fields.Text(readonly=True)
    desk_extension_id = fields.Many2one("pbx.telephony.extension", readonly=True)
    browser_extension_id = fields.Many2one("pbx.telephony.extension", readonly=True)

    @api.onchange("number")
    def _onchange_number(self):
        if self.number and self.number.isdigit() and not self.browser_number:
            self.browser_number = f"99{self.number}"

    @api.onchange("mode")
    def _onchange_mode(self):
        if self.mode == "person":
            self.create_browser = False
            self.add_devices = False
            self.set_user_extension = False

    def _person(self):
        return self.user_id.name if self.mode == "odoo" else (self.person_name or "").strip()

    def _check_free(self, number):
        """Free in Odoo (extensions, devices, users) and on FreePBX."""
        if not re.match(r"^\d{2,8}$", number or ""):
            raise UserError(_("%s is not a valid extension number (2 to 8 digits).", number or "-"))
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(active_test=False)
        if Ext.search_count([("number", "=", number)]):
            raise UserError(_("Extension %s already exists in Odoo.", number))
        if self.env["pbx.telephony.device"].sudo().with_context(active_test=False).search_count(
                [("extension", "=", number)]):
            raise UserError(_("%s is already a phone device in Odoo.", number))
        other = self.env["res.users"].sudo().with_context(active_test=False).search(
            ["|", ("pbx_extension", "=", number), ("voip_username", "=", number),
             ("id", "!=", self.user_id.id or 0)], limit=1)
        if other:
            raise UserError(_("%(number)s is already used by %(user)s.", number=number,
                              user=other.name))
        if self.env["pbx.telephony.pbx.api"]._pbx_list_extensions(number):
            raise UserError(_("Extension %s already exists on FreePBX. Run Sync from FreePBX "
                              "to bring it into Odoo.", number))

    def action_create(self):
        self.ensure_one()
        Ext = self.env["pbx.telephony.extension"]
        Ext._pbx_check_manager()
        name = self._person()
        if self.mode == "odoo" and not self.user_id:
            raise UserError(_("Choose the Odoo user."))
        if self.mode == "person" and not name:
            raise UserError(_("Enter the person's name."))
        if not self.create_desk and not (self.create_browser and self.mode == "odoo"):
            raise UserError(_("Choose at least one extension to create."))
        numbers = []
        if self.create_desk:
            numbers.append(self.number)
        browser = self.mode == "odoo" and self.create_browser
        if browser:
            if not self.browser_number and self.number:
                self.browser_number = f"99{self.number}"
            numbers.append(self.browser_number)
        if len(set(numbers)) != len(numbers):
            raise UserError(_("The desk and the browser phone need different numbers."))
        for number in numbers:
            self._check_free(number)
        common = {"category_id": self.category_id.id or False,
                  "user_id": self.user_id.id if self.mode == "odoo" else False,
                  "person_name": name if self.mode == "person" else False,
                  "person_email": self.person_email if self.mode == "person" else False,
                  "person_mobile": self.person_mobile if self.mode == "person" else False}
        created = Ext
        desk = browser_ext = Ext
        if self.create_desk:
            ctx = {} if self.set_user_extension else {"pbx_no_user_sync": True}
            desk = Ext.with_context(**ctx).create(dict(
                common, number=self.number, name=name[:50], kind=self.desk_kind,
                max_contacts=3, secret=new_secret()))
            created |= desk
        if browser:
            browser_ext = Ext.create(dict(
                common, number=self.browser_number, name=f"{name} (Odoo)"[:50], kind="browser",
                max_contacts=1, secret=new_secret()))
            created |= browser_ext
        ok, errors = created._pbx_push()
        lines = []
        for ext in created:
            state = dict(ext._fields["pbx_state"].selection).get(ext.pbx_state)
            lines.append(_("%(number)s %(name)s: %(state)s", number=ext.number, name=ext.name,
                           state=state) + (f" ({ext.pbx_error})" if ext.pbx_error else ""))
        if self.mode == "odoo" and self.add_devices and self.user_id.pbx_extension:
            before = self.user_id.pbx_device_ids
            self.user_id.with_context(pbx_skip_analog=True).action_pbx_create_standard_devices()
            added = self.user_id.pbx_device_ids - before
            if added:
                lines.append(_("Devices added: %s", ", ".join(added.mapped("name"))))
        self.env["pbx.telephony.audit"]._pbx_log(
            "add_user", _("New phone user %(name)s: %(numbers)s", name=name,
                          numbers=", ".join(created.mapped("number"))),
            extension=desk or browser_ext, user=self.user_id,
            pbx_result="error" if errors else "ok", pbx_message="; ".join(errors))
        if errors:
            lines.append(_("Not on FreePBX yet: fix the problem and click Push to FreePBX on "
                           "the extension."))
        self.write({"state": "done", "result": "\n".join(lines),
                    "desk_extension_id": desk.id or False,
                    "browser_extension_id": browser_ext.id or False})
        return self._reopen()

    def _reopen(self):
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new", "name": _("Add phone user")}

    def action_linphone_setup(self):
        self.ensure_one()
        if not self.desk_extension_id:
            raise UserError(_("No desk/softphone extension was created."))
        return self.desk_extension_id.action_pbx_linphone_setup()

    def action_open_extensions(self):
        action = self.env["ir.actions.act_window"]._for_xml_id("pbx_telephony.pbx_extension_action")
        action["domain"] = [("id", "in", (self.desk_extension_id | self.browser_extension_id).ids)]
        return action
