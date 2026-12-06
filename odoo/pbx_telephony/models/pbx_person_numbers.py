# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""a Phone User's numbers.

- Incoming numbers: the lines of ``pbx.telephony.did.ring`` (number +
  priority). P2 on a number = the person rings when nobody on P1 answered.
- Outgoing numbers: the Odoo user's caller-ID pool (``pbx_did_pool_ids``,
  the same table as the number's "Outbound caller-ID pool") and the default.
- Call forwarding active: when none of the person's phones can be reached
  on a forwarding number, the call goes to their Work or Personal mobile
  (from the employee; the Phone User's Mobile for people without a login).
"""

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from ..tools.phone import forward_number

MOBILE_LINES = [("work", "Work mobile"), ("personal", "Personal mobile")]


class PbxTelephonyPerson(models.Model):
    _inherit = "pbx.telephony.person"

    incoming_ring_ids = fields.One2many("pbx.telephony.did.ring", "person_id", "Incoming numbers")
    outgoing_did_ids = fields.Many2many(
        "pbx.telephony.did", string="Outgoing numbers",
        compute="_compute_outgoing", inverse="_inverse_outgoing",
        help="Numbers this person may show as caller ID (the user's caller-ID pool). "
        "Needs an Odoo user.")
    outgoing_default_did_id = fields.Many2one(
        "pbx.telephony.did", "Default outgoing number",
        compute="_compute_outgoing", inverse="_inverse_outgoing",
        domain="[('id', 'in', outgoing_did_ids), ('state', '=', 'active')]")
    fwd_mobile = fields.Boolean(
        "Call forwarding active", tracking=True,
        help="On a forwarding number: when none of this person's phones (analog, desk, "
        "Linphone, Odoo phone) can be reached, the call goes to the mobile below.")
    fwd_mobile_line = fields.Selection(
        MOBILE_LINES, "Forward to", default="work", required=True, tracking=True,
        help="Taken from the employee (Work Mobile / Private Phone). People without an "
        "Odoo login: the Mobile on this form.")
    fwd_mobile_display = fields.Char("Forwards to", compute="_compute_fwd_mobile_display")

    @api.depends("user_id.pbx_did_pool_ids", "user_id.pbx_default_did_id")
    def _compute_outgoing(self):
        for person in self:
            user = person.user_id.sudo()
            person.outgoing_did_ids = user.pbx_did_pool_ids
            person.outgoing_default_did_id = user.pbx_default_did_id

    def _inverse_outgoing(self):
        # Phone Users are edited by telephony managers only (access rules);
        # the user's own record needs sudo.
        for person in self:
            if not person.user_id:
                if person.outgoing_did_ids or person.outgoing_default_did_id:
                    raise ValidationError(_(
                        "%s has no Odoo user: outgoing numbers need one.", person.name))
                continue
            person.user_id.sudo().write({
                "pbx_did_pool_ids": [(6, 0, person.outgoing_did_ids.ids)],
                "pbx_default_did_id": person.outgoing_default_did_id.id or False,
            })

    def _pbx_fwd_mobile_raw(self):
        self.ensure_one()
        if not self.user_id:
            return self.mobile or ""
        employee = self.user_id.sudo()._pbx_employee()
        if self.fwd_mobile_line == "personal":
            return employee.private_phone or ""
        return employee.mobile_phone or ""

    def _pbx_fwd_mobile_number(self):
        """91XXXXXXXXXX when call forwarding is active and the chosen mobile
        is an allowed forwarding number, else ""."""
        self.ensure_one()
        if not self.fwd_mobile:
            return ""
        mobile = forward_number(self._pbx_fwd_mobile_raw(), self.env)
        return mobile[1:] if mobile else ""

    @api.depends("fwd_mobile", "fwd_mobile_line", "mobile", "user_id")
    def _compute_fwd_mobile_display(self):
        for person in self:
            mobile = forward_number(person._pbx_fwd_mobile_raw(), self.env) if person.fwd_mobile else ""
            if not person.fwd_mobile:
                person.fwd_mobile_display = False
            elif mobile:
                m = mobile[1:]
                person.fwd_mobile_display = "+%s %s xxx %s" % (m[:2], m[2:4], m[-3:])
            else:
                person.fwd_mobile_display = _("No valid mobile")

    @api.constrains("fwd_mobile", "fwd_mobile_line")
    def _check_fwd_mobile(self):
        for person in self:
            if person.fwd_mobile and not forward_number(person._pbx_fwd_mobile_raw(), self.env):
                where = (_("the Mobile on this form") if not person.user_id else
                         _("the employee's Private Phone") if person.fwd_mobile_line == "personal"
                         else _("the employee's Work Mobile"))
                raise ValidationError(_(
                    "%(name)s: call forwarding needs a valid mobile number in international format in %(where)s.",
                    name=person.name, where=where))

    def _pbx_phone_targets(self, templates):
        """Dial targets of the person's phones that ring on incoming calls."""
        self.ensure_one()
        out = []
        for slot, number in self._pbx_numbers().items():
            if not self[f"ring_{slot}"]:
                continue
            analog = slot == "analog" and self.analog_type == "matrix"
            target = templates["analog" if analog else "pjsip"].replace("{ext}", number)
            if target not in out:
                out.append(target)
        return out
