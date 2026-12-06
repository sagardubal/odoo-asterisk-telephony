# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""What each player actually played (reported by the Pi)."""

from datetime import timedelta

from odoo import api, fields, models


class PbxPaLog(models.Model):
    _name = "pbx.pa.log"
    _description = "PA Play Log"
    _order = "played_at desc, id desc"

    device_id = fields.Many2one("pbx.pa.device", "Player", required=True, ondelete="cascade", index=True)
    played_at = fields.Datetime(required=True, index=True)
    name = fields.Char("Played", required=True)
    schedule_id = fields.Many2one("pbx.pa.schedule", ondelete="set null")
    command_id = fields.Many2one("pbx.pa.command", ondelete="set null")
    trigger = fields.Selection(
        [("schedule", "Schedule"), ("manual", "Play now"), ("paging", "Live paging")], default="schedule"
    )
    result = fields.Selection([("ok", "Played"), ("failed", "Failed"), ("skipped", "Skipped")], default="ok")
    message = fields.Char()

    @api.model
    def _pbx_pa_record(self, device, played):
        """``played``: [{at, name, schedule_id, command_id, trigger, result, message}] from the Pi."""
        Schedule = self.env["pbx.pa.schedule"].sudo().with_context(active_test=False)
        Command = self.env["pbx.pa.command"].sudo()
        vals = []
        for item in played[:200]:
            if not isinstance(item, dict):
                continue
            try:
                at = fields.Datetime.to_datetime(str(item.get("at") or "").replace("T", " ")[:19])
            except ValueError:
                at = False
            sch = Schedule.browse(int(item.get("schedule_id") or 0)).exists()
            cmd = Command.browse(int(item.get("command_id") or 0)).exists()
            if cmd and cmd.device_id == device and cmd.state in ("pending", "sent"):
                cmd._pbx_pa_ack(item.get("result", "ok") == "ok", item.get("message"))
            trigger = item.get("trigger") if item.get("trigger") in ("schedule", "manual", "paging") else (
                "manual" if cmd else "schedule")
            result = item.get("result") if item.get("result") in ("ok", "failed", "skipped") else "ok"
            vals.append({
                "device_id": device.id, "played_at": at or fields.Datetime.now(),
                "name": str(item.get("name") or "?")[:200], "schedule_id": sch.id or False,
                "command_id": cmd.id or False, "trigger": trigger, "result": result,
                "message": str(item.get("message") or "")[:200] or False,
            })
        return self.create(vals)

    @api.model
    def _cron_cleanup(self):
        self.search([("played_at", "<", fields.Datetime.now() - timedelta(days=90))]).unlink()
