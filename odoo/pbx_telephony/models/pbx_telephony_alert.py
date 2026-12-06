# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Telephony health alerts (cron every 5 minutes).

The cron asks the connector for /pbx/status and /pbx/health and checks:

  connector   unreachable for more than 10 minutes
  trunk:<x>   a trunk (Plivo, Matrix) down for more than 5 minutes
  gsm         the GSM link registration (gsm-gateway-reg) not registered
              for more than 5 minutes
  disk        free space on /var/spool/asterisk below 15 % or 5 GB
  logins      more than 20 failed SIP logins from INTERNET addresses in
              15 minutes (details under System > Failed Logins;
              office devices and the gateways' keep-alives do not count)
  asterisk    the connector answers but cannot read Asterisk's status

Thresholds are in Settings > Telephony > Health alerts. One alert record
per condition: it stays "pending" until the condition has lasted long
enough, then "open" (a To-Do for every Telephony manager and a message on
the alert), and is resolved automatically when the condition clears
(the To-Dos are marked done with a note). No repeat notifications while
it stays open. nothing is e-mailed: the message
has no recipients and the To-Dos are created without the assignment mail.
"""

import logging

from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)
GB = 1024 ** 3


class PbxTelephonyAlert(models.Model):
    _name = "pbx.telephony.alert"
    _description = "Telephony Alert"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "state_order, last_seen desc, id desc"

    code = fields.Char(required=True, index=True, readonly=True)
    name = fields.Char(required=True, readonly=True)
    state = fields.Selection(
        [("pending", "Watching"), ("open", "Open"), ("resolved", "Resolved")],
        default="pending", required=True, readonly=True, tracking=True, index=True)
    state_order = fields.Integer(compute="_compute_state_order", store=True)
    message = fields.Text(readonly=True)
    first_seen = fields.Datetime(readonly=True)
    last_seen = fields.Datetime(readonly=True)
    opened_at = fields.Datetime(readonly=True)
    resolved_at = fields.Datetime(readonly=True)

    @api.depends("state")
    def _compute_state_order(self):
        order = {"open": 0, "pending": 1, "resolved": 2}
        for alert in self:
            alert.state_order = order.get(alert.state, 3)

    @api.model
    def _pbx_setting(self, key, default):
        value = self.env["ir.config_parameter"].sudo().get_param(f"pbx_telephony.{key}")
        if value in (None, False, ""):
            return default
        if isinstance(default, bool):
            return str(value) in ("1", "True", "true")
        try:
            return type(default)(value)
        except (TypeError, ValueError):
            return default

    @api.model
    def _pbx_managers(self):
        group = self.env.ref("pbx_telephony.group_manager")
        return group.users.filtered(
            lambda u: u.active and not u.share and u.id not in (1,) and u.login != "__system__")

    # ------------------------------------------------------------------
    @api.model
    def _pbx_breaches(self, status, health):
        """{code: (name, message, minutes it must last)} for what is wrong now,
        plus the set of codes that could be checked this time."""
        get = self._pbx_setting
        trunk_min = get("alert_trunk_minutes", 5)
        breaches = {}
        checked = {"connector"}
        if not status["ok"] and not health["ok"]:
            breaches["connector"] = (
                _("PBX connector unreachable"),
                status["error"] or health["error"] or _("no answer"),
                get("alert_connector_minutes", 10))
            return breaches, checked
        data = status["data"] or {}
        checked.add("asterisk")
        if not status["ok"]:
            breaches["asterisk"] = (_("FreePBX status not available"),
                                    status["error"] or _("no answer"), trunk_min)
        else:
            for trunk in data.get("trunks") or []:
                code = f"trunk:{trunk.get('name')}"
                checked.add(code)
                if trunk.get("status") != "up":
                    breaches[code] = (_("Trunk %s down", trunk.get("name")),
                                      _("FreePBX reports trunk %(name)s as %(status)s.",
                                        name=trunk.get("name"), status=trunk.get("status")),
                                      trunk_min)
            gsm = data.get("gsm") or {}
            if gsm.get("name"):
                checked.add("gsm")
                if not gsm.get("registered"):
                    breaches["gsm"] = (_("GSM link not registered"),
                                       _("Registration %(name)s: %(status)s.", name=gsm.get("name"),
                                         status=gsm.get("status")), trunk_min)
        hdata = health["data"] or {}
        if health["ok"]:
            checked |= {"disk", "logins"}
            disk = hdata.get("disk") or {}
            pct, free = disk.get("free_pct"), disk.get("free_bytes")
            min_pct = get("alert_disk_pct", 15)
            min_gb = get("alert_disk_gb", 5)
            if (pct is not None and pct < min_pct) or (free is not None and free < min_gb * GB):
                breaches["disk"] = (_("FreePBX disk almost full"),
                                    _("%(path)s: %(gb).1f GB free (%(pct)s %%). Recordings use "
                                      "%(rec).1f GB.", path=disk.get("path"), gb=(free or 0) / GB,
                                      pct=pct, rec=(hdata.get("recordings_bytes") or 0) / GB), 0)
            failed, top = self.env["pbx.telephony.login.failure"]._pbx_internet_summary(15)
            threshold = get("alert_failed_logins", 20)
            if failed > threshold:
                banned = (hdata.get("fail2ban") or {}).get("banned_total", 0)
                breaches["logins"] = (_("Many failed SIP logins"),
                                      _("%(n)s failed logins from the internet in 15 minutes "
                                        "(limit %(limit)s): %(top)s. fail2ban has %(banned)s "
                                        "address(es) banned. Details: Telephony > System > "
                                        "Failed Logins.",
                                        n=failed, limit=threshold, top=top, banned=banned), 0)
        return breaches, checked

    @api.model
    def _cron_pbx_health(self):
        if self._pbx_setting("alerts_off", False):
            return
        self.env["pbx.telephony.login.failure"]._cron_pbx_fetch()
        Snapshot = self.env["pbx.telephony.pbx.snapshot"]
        status = Snapshot._pbx_get("status", max_age=60)
        health = Snapshot._pbx_get("health", max_age=60)
        breaches, checked = self._pbx_breaches(status, health)
        self._pbx_process(breaches, checked)

    @api.model
    def _pbx_process(self, breaches, checked, now=None):
        now = now or fields.Datetime.now()
        Alert = self.sudo()
        live = Alert.search([("state", "in", ["pending", "open"])])
        by_code = {a.code: a for a in live}
        for code, (name, message, minutes) in breaches.items():
            alert = by_code.get(code)
            if not alert:
                alert = Alert.create({"code": code, "name": name, "message": message,
                                      "first_seen": now, "last_seen": now})
            else:
                alert.write({"last_seen": now, "message": message})
            if alert.state == "pending" and (now - alert.first_seen).total_seconds() >= minutes * 60:
                alert._pbx_open()
        for code, alert in by_code.items():
            if code in breaches or code not in checked:
                continue  # still wrong, or could not be checked (connector down)
            if alert.state == "open":
                alert._pbx_resolve(now)
            else:
                alert.unlink()  # cleared before it became an alert

    def _pbx_open(self):
        for alert in self:
            alert.write({"state": "open", "opened_at": fields.Datetime.now()})
            managers = self._pbx_managers()
            # no partner_ids and no assignment mail: in Odoo only, never e-mail
            alert.message_post(
                body=_("%(name)s: %(message)s", name=alert.name, message=alert.message),
                message_type="notification", subtype_xmlid="mail.mt_note")
            for user in managers:
                alert.with_context(mail_activity_quick_update=True).activity_schedule(
                    "mail.mail_activity_data_todo", user_id=user.id,
                    summary=_("Telephony: %s", alert.name), note=alert.message)

    def _pbx_resolve(self, now=None):
        for alert in self:
            alert.write({"state": "resolved", "resolved_at": now or fields.Datetime.now()})
            note = _("Resolved automatically: the condition cleared.")
            alert.activity_ids.action_feedback(feedback=note)
            alert.message_post(body=note, message_type="notification")
