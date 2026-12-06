# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PbxPaPlayWizard(models.TransientModel):
    _name = "pbx.pa.play.wizard"
    _description = "PA: Play now"

    device_ids = fields.Many2many("pbx.pa.device", string="Players", required=True)
    audio_ids = fields.Many2many("pbx.pa.audio", string="Play", required=True)
    chime_id = fields.Many2one("pbx.pa.audio", "Chime first", domain=[("kind", "=", "chime")])
    repeat = fields.Integer(default=1)
    volume = fields.Integer(help="0 = the player's default volume")

    @api.model
    def _pbx_open(self, audios=None, devices=None):
        ctx = {}
        if audios:
            ctx["default_audio_ids"] = [(6, 0, audios.ids)]
        devices = devices or self.env["pbx.pa.device"].search([])
        ctx["default_device_ids"] = [(6, 0, devices.ids)]
        return {
            "type": "ir.actions.act_window",
            "name": _("Play now"),
            "res_model": self._name,
            "view_mode": "form",
            "target": "new",
            "context": ctx,
        }

    def action_send(self):
        self.ensure_one()
        if not 1 <= self.repeat <= 10:
            raise UserError(_("Repeat must be 1-10."))
        if not 0 <= self.volume <= 100:
            raise UserError(_("Volume must be 0-100."))
        self.env["pbx.pa.command"].create([{
            "device_id": dev.id, "kind": "play", "audio_ids": [(6, 0, self.audio_ids.ids)],
            "chime_id": self.chime_id.id, "repeat": self.repeat, "volume": self.volume,
        } for dev in self.device_ids])
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"message": _("Sent; the players start within about 15 seconds."),
                           "type": "success", "next": {"type": "ir.actions.act_window_close"}}}


class PbxPaKeyReveal(models.TransientModel):
    _name = "pbx.pa.key.reveal"
    _description = "PA player key (shown once)"

    device_id = fields.Many2one("pbx.pa.device", readonly=True)
    key = fields.Char(readonly=True)
    odoo_url = fields.Char(readonly=True)

    @api.model
    def _pbx_open(self, device, key):
        wiz = self.create({
            "device_id": device.id, "key": key,
            "odoo_url": self.env["ir.config_parameter"].sudo().get_param("web.base.url"),
        })
        return {
            "type": "ir.actions.act_window",
            "name": _("Player key - copy it now"),
            "res_model": self._name,
            "res_id": wiz.id,
            "view_mode": "form",
            "target": "new",
        }
