# Copyright 2025 Dixmit
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import re

from odoo import api, fields, models
from odoo.exceptions import ValidationError


class ResUsers(models.Model):
    _inherit = "res.users"

    voip_pbx_id = fields.Many2one("voip.pbx")
    voip_username = fields.Char()
    voip_password = fields.Char()

    @api.constrains("voip_username")
    def _check_voip_username(self):
        for user in self:
            if user.voip_username and not re.fullmatch(r"\d{2,8}", user.voip_username):
                raise ValidationError(
                    "The PBX username must be a 2 to 8 digit extension number."
                )

    @property
    def SELF_READABLE_FIELDS(self):
        return super().SELF_READABLE_FIELDS + [
            "voip_pbx_id",
            "voip_username",
            "voip_password",
        ]

    @property
    def SELF_WRITEABLE_FIELDS(self):
        # voip_pbx_id / voip_username / voip_password are admin-only: the
        # username becomes a dialplan extension (see the constraint below)
        return super().SELF_WRITEABLE_FIELDS

    def _voip_get_info(self):
        return {
            "pbx_id": self.voip_pbx_id.id,
            "pbx": self.voip_pbx_id.name,
            "pbx_domain": self.voip_pbx_id.domain,
            "pbx_ws": self.voip_pbx_id.ws_server,
            "mode": (
                self.voip_username and self.voip_password and self.voip_pbx_id.mode
            )
            or "test",
            "pbx_username": self.voip_username,
            "pbx_password": self.voip_password,
            "tones": {
                "dialtone": "/pbx_telephony/static/audio/dialtone.mp3",
                "calltone": "/pbx_telephony/static/audio/calltone.mp3",
                "ringbacktone": "/pbx_telephony/static/audio/ringbacktone.mp3",
                # Local change: soft call-waiting beep (a second call while on a call)
                "waitbeep": "/pbx_telephony/static/audio/waitbeep.mp3",
            },
        }
