# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Telephony only for the companies that have it switched on
(by default the main company). A module cannot be installed per company, so
the phone widgets, menus and call actions check the companies selected in the
company switcher instead."""

import re

from odoo import api, fields, models
from odoo.http import request


class ResCompany(models.Model):
    _inherit = "res.company"

    pbx_telephony_enabled = fields.Boolean(
        "Telephony",
        help="Telephony (phone widget, Telephony menus, click-to-call) is available "
        "when this company is selected in the company switcher. Calls from the PBX "
        "are logged and routed whatever this setting.",
    )

    @api.model
    def _pbx_selected_companies(self):
        """The companies ticked in the company switcher. RPCs carry them in the
        context; a page load (session info, menus) only has the cids cookie."""
        if "allowed_company_ids" not in self.env.context and request:
            user_company_ids = self.env.user.company_ids.ids
            ids = [int(c) for c in re.split(r"[-,]", request.cookies.get("cids") or "")
                   if c.isdigit() and int(c) in user_company_ids]
            if ids:
                return self.browse(ids)
        return self.env.companies

    @api.model
    def _pbx_telephony_on(self, companies=None):
        """True if one of ``companies`` (default: the selected ones) has Telephony."""
        if companies is None:
            companies = self._pbx_selected_companies()
        return any(companies.sudo().mapped("pbx_telephony_enabled"))

    @api.model
    def _pbx_telephony_enable_default(self):
        """On install: switch Telephony on for the main company unless a company
        already has it."""
        Company = self.sudo()
        if Company.search_count([("pbx_telephony_enabled", "=", True)]):
            return Company.browse()
        pbx = self.env.ref("base.main_company", raise_if_not_found=False)
        if pbx:
            pbx.pbx_telephony_enabled = True
        return pbx
