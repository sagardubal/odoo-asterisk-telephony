# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, fields, models

from ..tools.phone import normalize_phone


class ResPartner(models.Model):
    """Normalised phone keys so routing and call events can match callers."""

    _inherit = "res.partner"

    pbx_phone_norm = fields.Char(
        "Phone (E.164)",
        compute="_compute_pbx_phone_keys",
        store=True,
        index="btree_not_null",
        help="Normalised phone used by call routing.",
    )
    pbx_mobile_norm = fields.Char(
        "Mobile (E.164)",
        compute="_compute_pbx_phone_keys",
        store=True,
        index="btree_not_null",
    )

    @api.depends("phone", "mobile")
    def _compute_pbx_phone_keys(self):
        for partner in self:
            partner.pbx_phone_norm = normalize_phone(partner.phone, self.env) or False
            partner.pbx_mobile_norm = normalize_phone(partner.mobile, self.env) or False

    @api.model
    def _pbx_find_by_phone(self, phone, companies=None):
        """Best matching partner for a phone number (empty recordset if none).
        ``companies``: only a contact those companies may see (no
        company, or one of them / a parent - the "res.partner company" rule), so
        a call is never linked to a contact its user cannot read."""
        norm = normalize_phone(phone, self.env)
        if not norm:
            return self.browse()
        domain = ["|", ("pbx_phone_norm", "=", norm), ("pbx_mobile_norm", "=", norm)]
        if companies is not None:
            domain += ["|", ("company_id", "=", False), ("company_id", "parent_of", companies.ids)]
        return self.search(
            domain,
            order="is_company desc, write_date desc",
            limit=1,
        )
