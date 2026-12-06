# Copyright 2025 Dixmit
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, models
from odoo.osv import expression


class VoipOcaCall(models.Model):
    _inherit = "res.partner"

    def format_partner(self):
        return {
            "id": self.id,
            "type": "partner",
            "displayName": self.display_name,
            "email": self.email,
            "landlineNumber": self.phone,
            "mobileNumber": self.mobile,
            "name": self.name,
        }

    @api.model
    def pbx_phone_directory(self):
        """Added in this module: every number the Odoo phone's Contacts tab
        lists above the customers: people, shared desks, other extensions,
        team queues (401...) and conference rooms (800). Names and numbers
        only, for any internal user."""
        if self.env.user.share:
            return []
        return self.env["pbx.telephony.person"]._pbx_directory()

    @api.model
    def voip_get_contacts(self, _search, offset, limit, pbx_colleagues=True):
        domain = ["|", ("phone", "!=", False), ("mobile", "!=", False)]
        if _search:
            search_fields = ["name", "phone", "mobile", "email"]
            search_domain = expression.OR(
                [[(field, "ilike", _search)] for field in search_fields]
            )
            domain = expression.AND([domain, search_domain])
        contacts = self.search(domain, offset=offset, limit=limit)
        colleagues = (self._pbx_colleague_contacts(_search)
                      if pbx_colleagues and _search and not offset else [])
        return colleagues + [contact.format_partner() for contact in contacts]

    @api.model
    def _pbx_colleague_contacts(self, _search, limit=10):
        """Local change: colleagues with a phone, matched by name or extension, listed
        before customers so the phone widget doubles as the company directory
        (same people as the LDAP directory). Only extensions, never mobiles."""
        users = self.env["res.users"].sudo().search(
            [("share", "=", False), "|", ("pbx_extension", "!=", False),
             ("voip_username", "!=", False),
             "|", "|", ("name", "ilike", _search), ("pbx_extension", "=like", f"{_search}%"),
             ("voip_username", "=like", f"{_search}%")],
            limit=limit, order="name",
        )
        result = []
        Person = self.env["pbx.telephony.person"]
        hidden = Person._pbx_hidden_numbers()
        for user in users:
            # a hidden Odoo phone (99117) is listed as the desk (117)
            ext = Person._pbx_visible_number(user.pbx_extension or user.voip_username, hidden)
            if not (_search.lower() in (user.name or "").lower() or ext.startswith(_search)):
                continue  # matched only by the hidden Odoo phone number
            result.append({
                "id": user.partner_id.id,
                "type": "partner",
                "displayName": f"{user.name} · ext {ext}",
                "email": user.email,
                "landlineNumber": ext,
                "mobileNumber": False,
                "name": user.name,
            })
        return result

    def get_activity_main_partner_id(self):
        """Override to return the partner itself."""
        return self
