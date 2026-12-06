# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Play now / Stop for a player. The Pi picks pending commands up with its
heartbeat (every ~15 s), runs them and acknowledges."""

from datetime import timedelta

from odoo import api, fields, models


class PbxPaCommand(models.Model):
    _name = "pbx.pa.command"
    _description = "PA Command"
    _order = "id desc"

    device_id = fields.Many2one("pbx.pa.device", "Player", required=True, ondelete="cascade")
    kind = fields.Selection([("play", "Play"), ("stop", "Stop")], required=True, default="play")
    audio_ids = fields.Many2many("pbx.pa.audio", string="Play")
    chime_id = fields.Many2one("pbx.pa.audio", "Chime first")
    repeat = fields.Integer(default=1)
    volume = fields.Integer(help="0 = the player's default")
    schedule_id = fields.Many2one("pbx.pa.schedule", ondelete="set null")
    state = fields.Selection(
        [("pending", "Waiting for the player"), ("sent", "Sent"), ("done", "Played"),
         ("failed", "Failed"), ("expired", "Expired")],
        default="pending", required=True, readonly=True,
    )
    sent_at = fields.Datetime(readonly=True)
    done_at = fields.Datetime(readonly=True)
    result = fields.Char(readonly=True)

    def _pbx_pa_json(self):
        self.ensure_one()
        return {
            "id": self.id,
            "kind": self.kind,
            "items": self.audio_ids.ids,
            "audios": [a._pbx_pa_json() for a in (self.audio_ids | self.chime_id).filtered("active")],
            "chime": self.chime_id.id or False,
            "repeat": max(1, self.repeat or 1),
            "volume": self.volume or False,
            "schedule_id": self.schedule_id.id or False,
        }

    def _pbx_pa_ack(self, ok, result=""):
        self.write({"state": "done" if ok else "failed", "done_at": fields.Datetime.now(),
                    "result": str(result or "")[:200] or False})

    @api.model
    def _cron_expire(self):
        """A Play now nobody picked up within 10 minutes is not played later."""
        old = fields.Datetime.now() - timedelta(minutes=10)
        self.search([("state", "=", "pending"), ("create_date", "<", old)]).write({"state": "expired"})
        self.search([("create_date", "<", fields.Datetime.now() - timedelta(days=60))]).unlink()
