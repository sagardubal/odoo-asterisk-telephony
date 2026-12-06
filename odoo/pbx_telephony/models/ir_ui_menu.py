# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import api, models


class IrUiMenu(models.Model):
    _inherit = "ir.ui.menu"

    @api.model
    def load_menus(self, debug):
        """no Telephony app (My Phone, PA / Announcements ...) when
        Telephony is off for the selected companies. Filtered after Odoo's
        cache, which is per user and not per company."""
        menus = super().load_menus(debug)
        if self.env["res.company"]._pbx_telephony_on():
            return menus
        app = self.env.ref("pbx_telephony.menu_pbx_telephony_app", raise_if_not_found=False)
        if not app or app.id not in menus:
            return menus
        hidden = {app.id}
        todo = [app.id]
        while todo:
            children = menus.get(todo.pop(), {}).get("children") or []
            todo.extend(c for c in children if c not in hidden)
            hidden.update(children)
        # a copy: the cached dict is shared by every request of this user
        menus = {key: value for key, value in menus.items() if key not in hidden}
        root = dict(menus["root"])
        root["children"] = [c for c in root["children"] if c not in hidden]
        menus["root"] = root
        return menus
