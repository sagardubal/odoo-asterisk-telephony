# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""A PA player (Raspberry Pi + amplifier). The Pi's agent talks to
/pbx_pa/api/v1 with a device key: only its SHA-256 hash is stored, the key
itself is shown once when generated. Live paging is a normal SIP extension on
FreePBX (a Phone User in Telephony) that the Pi registers and auto-answers.
"""

import hashlib
import json
import secrets
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models

KEY_PREFIX = "pbx_pa_"
ONLINE_WINDOW = timedelta(minutes=3)


def hash_key(key):
    return hashlib.sha256(str(key or "").encode()).hexdigest()


class PbxPaDevice(models.Model):
    _name = "pbx.pa.device"
    _description = "PA Player"
    _order = "name, id"

    name = fields.Char(required=True, help="Where it plays, e.g. 'Factory floor'.")
    active = fields.Boolean(default=True)
    location = fields.Char()
    volume = fields.Integer(default=70, help="Default volume, 0-100 %.")
    # live paging on its own level; music pauses while someone speaks
    paging_volume = fields.Integer(default=80, help="Volume while someone speaks on the paging number, 0-100 %.")
    key_hash = fields.Char(readonly=True, copy=False, groups="base.group_system")
    key_prefix = fields.Char("Key", readonly=True, copy=False)
    paging_person_id = fields.Many2one(
        "pbx.telephony.person", "Paging extension",
        help="Phone User whose VoIP number the Pi registers and auto-answers: dial it from "
        "any phone to speak over the speakers.",
    )
    paging_number = fields.Char(related="paging_person_id.voip_number", string="Paging number")
    last_seen = fields.Datetime(readonly=True)
    last_ip = fields.Char("Last IP", readonly=True)
    agent_version = fields.Char(readonly=True)
    now_playing = fields.Char(readonly=True)
    status_detail = fields.Text("Last status", readonly=True)
    online = fields.Boolean(compute="_compute_online")
    config_version = fields.Char(compute="_compute_config_version")
    command_ids = fields.One2many("pbx.pa.command", "device_id")
    log_ids = fields.One2many("pbx.pa.log", "device_id")

    _sql_constraints = [
        ("volume_range", "CHECK(volume >= 0 AND volume <= 100)", "Volume must be 0-100."),
        ("paging_volume_range", "CHECK(paging_volume >= 0 AND paging_volume <= 100)",
         "Paging volume must be 0-100."),
    ]

    @api.depends("last_seen")
    def _compute_online(self):
        limit = fields.Datetime.now() - ONLINE_WINDOW
        for dev in self:
            dev.online = bool(dev.last_seen and dev.last_seen >= limit)

    def _compute_config_version(self):
        for dev in self:
            dev.config_version = hashlib.sha256(
                json.dumps(dev._pbx_pa_config(include_version=False), sort_keys=True).encode()
            ).hexdigest()[:16]

    # ------------------------------------------------------------------
    # key
    # ------------------------------------------------------------------
    def action_new_key(self):
        """New device key (the old one stops working at once), shown once."""
        self.ensure_one()
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        self.sudo().write({"key_hash": hash_key(key), "key_prefix": key[: len(KEY_PREFIX) + 6] + "…"})
        return self.env["pbx.pa.key.reveal"]._pbx_open(self, key)

    @api.model
    def _pbx_pa_from_key(self, key):
        if not key or not str(key).startswith(KEY_PREFIX):
            return self.browse()
        return self.sudo().search([("key_hash", "=", hash_key(key)), ("active", "=", True)], limit=1)

    # ------------------------------------------------------------------
    # what the Pi plays
    # ------------------------------------------------------------------
    def _pbx_pa_schedules(self):
        self.ensure_one()
        return self.env["pbx.pa.schedule"].sudo().search([
            ("active", "=", True),
            "|", ("device_ids", "=", False), ("device_ids", "in", self.id),
        ])

    def _pbx_pa_config(self, include_version=True):
        self.ensure_one()
        schedules = self._pbx_pa_schedules()
        audios = (schedules.item_ids | schedules.chime_id).filtered("active")
        tz = self.env.company.partner_id.tz or "UTC"
        cfg = {
            "device": {"id": self.id, "name": self.name, "volume": self.volume,
                       "paging_volume": self.paging_volume,
                       "paging_number": self.paging_number or False},
            "timezone": tz,
            "audios": [a._pbx_pa_json() for a in audios.sorted("id")],
            "schedules": [s._pbx_pa_json() for s in schedules.sorted("id")],
        }
        if include_version:
            cfg["config_version"] = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
        return cfg

    def _pbx_pa_heartbeat(self, payload, ip=None):
        """Store the Pi's status and plays; return the commands it has to run."""
        self.ensure_one()
        payload = payload if isinstance(payload, dict) else {}
        vals = {"last_seen": fields.Datetime.now(), "last_ip": ip or False}
        if "version" in payload:
            vals["agent_version"] = str(payload.get("version") or "")[:32]
        if "playing" in payload:
            vals["now_playing"] = str(payload.get("playing") or "")[:200] or False
        if "status" in payload:
            vals["status_detail"] = str(payload.get("status") or "")[:2000] or False
        self.sudo().write(vals)
        self.env["pbx.pa.log"].sudo()._pbx_pa_record(self, payload.get("played") or [])
        for item in payload.get("durations") or []:
            audio = self.env["pbx.pa.audio"].sudo().browse(int(item.get("audio_id") or 0)).exists()
            if audio and item.get("seconds"):
                audio.duration = float(item["seconds"])
        commands = self.env["pbx.pa.command"].sudo().search(
            [("device_id", "=", self.id), ("state", "=", "pending")], order="id")
        out = [c._pbx_pa_json() for c in commands]
        commands.write({"state": "sent", "sent_at": fields.Datetime.now()})
        return {"commands": out, "config_version": self._pbx_pa_config()["config_version"]}

    # ------------------------------------------------------------------
    # dashboard (Telephony > PA / Announcements > Dashboard)
    # ------------------------------------------------------------------
    @api.model
    def get_pa_dashboard(self):
        """Everything the PA dashboard shows, in the company time zone."""
        self.check_access("read")
        tz = ZoneInfo(self.env.company.partner_id.tz or "UTC")
        now_utc = fields.Datetime.now()
        now_local = now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
        day_start = datetime.combine(now_local.date(), time.min, tz).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        fmt = lambda dt: dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%H:%M") if dt else ""
        Log = self.env["pbx.pa.log"]
        devices = self.search([])
        players = [{
            "id": d.id, "name": d.name, "location": d.location or "", "online": d.online,
            "now_playing": d.now_playing or "", "last_seen": fmt(d.last_seen) if d.last_seen else "",
            "last_seen_day": d.last_seen and d.last_seen < day_start, "volume": d.volume,
            "paging_number": d.paging_number or "", "has_key": bool(d.key_prefix),
        } for d in devices]
        logs_today = Log.search([("played_at", ">=", day_start)])
        played_by_schedule = {}
        for log in logs_today.filtered("schedule_id"):
            played_by_schedule.setdefault(log.schedule_id.id, log)
        today = []
        weekday = now_local.weekday()
        Schedule = self.env["pbx.pa.schedule"]
        for sch in Schedule.search([("active", "=", True)]):
            if weekday not in sch._days():
                continue
            if (sch.date_from and now_local.date() < sch.date_from) or (sch.date_to and now_local.date() > sch.date_to):
                continue
            h, m = divmod(int(round(sch.start_time * 60)) % 1440, 60)
            start = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
            log = played_by_schedule.get(sch.id)
            if log:
                status = "failed" if log.result == "failed" else "played"
            elif start > now_local:
                status = "upcoming"
            elif now_local - start < timedelta(minutes=5):
                status = "due"
            else:
                status = "missed"
            today.append({
                "id": sch.id, "time": sch._hhmm(), "name": sch.name, "kind": sch.kind,
                "items": ", ".join(sch.item_ids.mapped("name")),
                "players": ", ".join(sch.device_ids.mapped("name")) or _("All players"),
                "status": status, "played_at": fmt(log.played_at) if log else "",
            })
        today.sort(key=lambda r: r["time"])
        nxt = next((r for r in today if r["status"] == "upcoming"), None)
        if nxt:
            nxt["status"] = "next"
        recent = [{
            "at": fmt(l.played_at), "day": l.played_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%d %b"),
            "player": l.device_id.name, "name": l.name, "trigger": l.trigger, "result": l.result,
        } for l in Log.search([], limit=12)]
        quick = [{"id": a.id, "name": a.name, "kind": a.kind} for a in self.env["pbx.pa.audio"].search(
            [("kind", "in", ("announcement", "chime"))], limit=16)]
        Command = self.env["pbx.pa.command"]
        return {
            "now": now_local.strftime("%a %d %b, %H:%M"),
            "kpis": {
                "players_online": sum(1 for p in players if p["online"]),
                "players_total": len(players),
                "schedules_active": Schedule.search_count([("active", "=", True)]),
                "today_total": len(today),
                "plays_today": len(logs_today.filtered(lambda l: l.result == "ok")),
                "failed_today": len(logs_today.filtered(lambda l: l.result == "failed"))
                + sum(1 for r in today if r["status"] == "missed"),
                "pending": Command.search_count([("state", "in", ("pending", "sent"))]),
                "music": self.env["pbx.pa.audio"].search_count([("kind", "=", "music")]),
            },
            "players": players,
            "today": today,
            "next": nxt,
            "recent": recent,
            "quick": quick,
        }

    def action_stop(self):
        self.env["pbx.pa.command"].create([{"device_id": d.id, "kind": "stop"} for d in self])
        return True

    def action_play_now(self):
        return self.env["pbx.pa.play.wizard"]._pbx_open(devices=self)
