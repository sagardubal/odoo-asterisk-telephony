# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""When the PA plays what. The Pi keeps a copy and runs it on its own clock,
so a schedule still plays when Odoo or the network is down.

- Announcement: optional chime, then the items in order, ``repeat`` times.
- Music: the items as a playlist, looped for ``duration_minutes`` (0 = once).
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

DAYS = [("mon", "Mon"), ("tue", "Tue"), ("wed", "Wed"), ("thu", "Thu"), ("fri", "Fri"),
        ("sat", "Sat"), ("sun", "Sun")]


class PbxPaSchedule(models.Model):
    _name = "pbx.pa.schedule"
    _description = "PA Schedule"
    _order = "start_time, name, id"

    name = fields.Char(required=True, help="e.g. 'Lunch break start'")
    active = fields.Boolean(default=True)
    kind = fields.Selection(
        [("announcement", "Announcement"), ("music", "Music")], required=True, default="announcement"
    )
    start_time = fields.Float("Time", required=True, help="Local time, e.g. 13:00")
    mon = fields.Boolean("Mon", default=True)
    tue = fields.Boolean("Tue", default=True)
    wed = fields.Boolean("Wed", default=True)
    thu = fields.Boolean("Thu", default=True)
    fri = fields.Boolean("Fri", default=True)
    sat = fields.Boolean("Sat", default=True)
    sun = fields.Boolean("Sun", default=False)
    date_from = fields.Date("From", help="Empty = always")
    date_to = fields.Date("Until", help="Empty = always")
    chime_id = fields.Many2one("pbx.pa.audio", "Chime first", domain=[("kind", "=", "chime")])
    item_ids = fields.Many2many(
        "pbx.pa.audio", "pbx_pa_schedule_audio_rel", "schedule_id", "audio_id", "Play",
        help="Played in this order.",
    )
    repeat = fields.Integer(default=1, help="Announcements: how many times to play the items.")
    duration_minutes = fields.Integer(
        "Music for (min)", default=0, help="Music: loop the playlist this long; 0 = play it once."
    )
    shuffle = fields.Boolean(help="Music: random order.")
    volume = fields.Integer(help="0 = the player's default volume.")
    device_ids = fields.Many2many("pbx.pa.device", string="Players", help="Empty = all players")
    days_label = fields.Char("Days", compute="_compute_days_label")
    next_run = fields.Datetime(compute="_compute_next_run")

    _sql_constraints = [
        ("volume_range", "CHECK(volume >= 0 AND volume <= 100)", "Volume must be 0-100."),
        ("repeat_range", "CHECK(repeat >= 1 AND repeat <= 10)", "Repeat must be 1-10."),
        ("duration_range", "CHECK(duration_minutes >= 0 AND duration_minutes <= 600)",
         "Music length must be 0-600 minutes."),
    ]

    @api.constrains("start_time")
    def _check_time(self):
        for sch in self:
            if not 0 <= sch.start_time < 24:
                raise ValidationError(_("%s: the time must be between 00:00 and 23:59.", sch.name))

    @api.constrains("item_ids", "active")
    def _check_items(self):
        for sch in self:
            if sch.active and not sch.item_ids:
                raise ValidationError(_("%s: choose what to play.", sch.name))

    @api.constrains("date_from", "date_to")
    def _check_dates(self):
        for sch in self:
            if sch.date_from and sch.date_to and sch.date_to < sch.date_from:
                raise ValidationError(_("%s: 'Until' is before 'From'.", sch.name))

    def _days(self):
        return [i for i, (f, _l) in enumerate(DAYS) if self[f]]

    @api.depends(*[d for d, _l in DAYS])
    def _compute_days_label(self):
        for sch in self:
            days = sch._days()
            if len(days) == 7:
                sch.days_label = _("Every day")
            elif days == [0, 1, 2, 3, 4, 5]:
                sch.days_label = _("Mon-Sat")
            elif days == [0, 1, 2, 3, 4]:
                sch.days_label = _("Mon-Fri")
            else:
                sch.days_label = ", ".join(DAYS[i][1] for i in days) or _("Never")

    def _hhmm(self):
        minutes = int(round(self.start_time * 60)) % (24 * 60)
        return "%02d:%02d" % divmod(minutes, 60)

    def _tz(self):
        return ZoneInfo(self.env.company.partner_id.tz or "UTC")

    def _compute_next_run(self):
        now = fields.Datetime.now()
        for sch in self:
            sch.next_run = sch._pbx_next_run(now) if sch.active else False

    def _pbx_next_run(self, now_utc):
        """Next start (naive UTC) at or after ``now_utc``, or False."""
        self.ensure_one()
        tz = self._tz()
        days = self._days()
        if not days:
            return False
        local_now = now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz)
        h, m = divmod(int(round(self.start_time * 60)) % (24 * 60), 60)
        for add in range(0, 370):
            day = local_now.date() + timedelta(days=add)
            if day.weekday() not in days:
                continue
            if self.date_from and day < self.date_from:
                continue
            if self.date_to and day > self.date_to:
                return False
            start = datetime.combine(day, time(h, m), tz)
            if start >= local_now.replace(second=0, microsecond=0):
                return start.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        return False

    def _pbx_pa_json(self):
        self.ensure_one()
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "time": self._hhmm(),
            "days": self._days(),
            "date_from": fields.Date.to_string(self.date_from) if self.date_from else False,
            "date_to": fields.Date.to_string(self.date_to) if self.date_to else False,
            "chime": self.chime_id.id if self.chime_id.active else False,
            "items": self.item_ids.filtered("active").ids,
            "repeat": self.repeat,
            "duration_minutes": self.duration_minutes,
            "shuffle": self.shuffle,
            "volume": self.volume or False,
        }

    def action_run_now(self):
        """Play this schedule's content now on its players."""
        Command = self.env["pbx.pa.command"]
        for sch in self:
            devices = sch.device_ids or self.env["pbx.pa.device"].search([])
            Command.create([{
                "device_id": dev.id, "kind": "play", "schedule_id": sch.id,
                "audio_ids": [(6, 0, sch.item_ids.ids)], "chime_id": sch.chime_id.id,
                "repeat": sch.repeat, "volume": sch.volume,
            } for dev in devices])
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"message": _("Sent to the players; they play it within a minute."),
                           "type": "success"}}
