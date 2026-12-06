# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Failed SIP logins, with details.

Every 5 minutes (with the health check) Odoo asks the connector for the
failed logins since the last fetch (GET /pbx/auth-failures?since=T) and adds
them up per hour, address, account and reason. Each row says where the
address is (office LAN, analog gateway, internet), whether fail2ban has it
banned, which extension the account is, and what it most likely means.

The "Many failed SIP logins" health alert counts INTERNET addresses only:
the gateways' keep-alives and office devices are expected noise.
"""

import ipaddress
import logging
from datetime import datetime, timedelta, timezone

from odoo import _, api, fields, models

from .pbx_telephony_pbx_api import PbxPbxError

_logger = logging.getLogger(__name__)

EVENTS = [
    ("InvalidAccountID", "Unknown account"),
    ("ChallengeResponseFailed", "Wrong password"),
    ("InvalidPassword", "Wrong password"),
    ("FailedACL", "Address not allowed"),
    ("AuthMethodNotAllowed", "Login method not allowed"),
]
SOURCES = [("internet", "Internet"), ("lan", "Office LAN"), ("gateway", "Analog gateway"),
           ("unknown", "Unknown")]
SINCE_PARAM = "pbx_telephony.auth_failures_since"
KEEP_DAYS = 90


class PbxTelephonyLoginFailure(models.Model):
    _name = "pbx.telephony.login.failure"
    _description = "Failed SIP Logins"
    _order = "hour desc, count desc, id desc"
    _rec_name = "ip"

    hour = fields.Datetime("Hour", required=True, index=True, readonly=True,
                           help="Start of the hour the attempts fall in.")
    ip = fields.Char("Address", index=True, readonly=True)
    account = fields.Char("Account tried", index=True, readonly=True,
                          help="The SIP user name sent (empty = none).")
    event = fields.Selection(EVENTS, "Reason", index=True, readonly=True)
    transport = fields.Char(readonly=True)
    count = fields.Integer("Attempts", readonly=True, aggregator="sum")
    first_seen = fields.Datetime("First", readonly=True)
    last_seen = fields.Datetime("Last", readonly=True)
    source = fields.Selection(SOURCES, "From", index=True, readonly=True)
    banned = fields.Boolean("Banned by fail2ban", readonly=True,
                            help="Banned when the row was last updated.")
    extension_id = fields.Many2one("pbx.telephony.extension", "Extension", readonly=True,
                                   ondelete="set null", index="btree_not_null")
    person = fields.Char("User / person", related="extension_id.assigned_to")
    diagnosis = fields.Char("Likely cause", readonly=True)

    _sql_constraints = [("bucket_uniq", "unique(hour, ip, account, event)",
                         "One row per hour, address, account and reason.")]

    # ------------------------------------------------------------------
    @api.model
    def _pbx_source(self, ip, gateway_ips):
        if not ip:
            return "unknown"
        if ip in gateway_ips:
            return "gateway"
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return "unknown"
        return "lan" if (addr.is_private or addr.is_loopback) else "internet"

    @api.model
    def _pbx_diagnose(self, source, account, event, ext):
        if source == "gateway" and account == "heartbeat":
            return _("Gateway keep-alive (the Dinstar's SIP heartbeat): harmless.")
        if event in ("ChallengeResponseFailed", "InvalidPassword"):
            if ext:
                return _("Wrong password for extension %s: a phone with an old password "
                         "(Show password / Linphone setup, then re-enter it).", ext.number)
            return _("Wrong password for an account that is not on FreePBX.")
        if event == "InvalidAccountID":
            if not account:
                return _("Request without a user name (keep-alive / OPTIONS from a device or "
                         "router): harmless on the LAN.") if source != "internet" else \
                    _("Scanner probing without a user name.")
            if source == "internet":
                return _("Internet scanner guessing account '%s'.", account)
            return _("A device asks for account '%s', which FreePBX does not have: remove it "
                     "from the device or create the extension.", account)
        if event == "FailedACL":
            return _("Address not allowed for this account (FreePBX permit/deny).")
        return False

    @api.model
    def _cron_pbx_fetch(self):
        """Fetch new failed logins from the connector and add them up."""
        icp = self.env["ir.config_parameter"].sudo()
        since = float(icp.get_param(SINCE_PARAM) or 0)
        try:
            data = self.env["pbx.telephony.pbx.api"]._pbx_call(
                "GET", "/pbx/auth-failures", params={"since": since}, timeout=30)
        except PbxPbxError as e:
            _logger.info("pbx_telephony: failed logins not fetched: %s", e)
            return False
        if not data.get("ok"):
            return False
        gateway_ips = set(self.env["pbx.telephony.gateway"].sudo().search([]).mapped("host"))
        banned = set(data.get("banned") or [])
        Ext = self.env["pbx.telephony.extension"].sudo().with_context(active_test=False)
        exts = {e.number: e for e in Ext.search([("number", "in", list(
            {r.get("account") for r in data.get("rows") or [] if r.get("account")}))])}
        Row = self.sudo()
        events = dict(EVENTS)
        for r in data.get("rows") or []:
            event = r.get("event") if r.get("event") in events else False
            first = datetime.fromtimestamp(float(r["first"]), tz=timezone.utc).replace(tzinfo=None)
            last = datetime.fromtimestamp(float(r["last"]), tz=timezone.utc).replace(tzinfo=None)
            hour = last.replace(minute=0, second=0, microsecond=0)
            ip, account = (r.get("ip") or "")[:45], (r.get("account") or "")[:80]
            ext = exts.get(account)
            source = self._pbx_source(ip, gateway_ips)
            row = Row.search([("hour", "=", hour), ("ip", "=", ip), ("account", "=", account),
                              ("event", "=", event)], limit=1)
            vals = {"last_seen": last, "banned": ip in banned, "transport": r.get("transport")}
            if row:
                vals["count"] = row.count + int(r.get("count") or 0)
                vals["first_seen"] = min(row.first_seen or first, first)
                row.write(vals)
            else:
                vals.update({
                    "hour": hour, "ip": ip, "account": account, "event": event,
                    "count": int(r.get("count") or 0), "first_seen": first, "source": source,
                    "extension_id": ext.id if ext else False,
                    "diagnosis": self._pbx_diagnose(source, account, event, ext),
                })
                Row.create(vals)
        until = float(data.get("until") or since)
        if until > since:
            icp.set_param(SINCE_PARAM, repr(until))
        Row.search([("hour", "<", fields.Datetime.now() - timedelta(days=KEEP_DAYS))]).unlink()
        return True

    @api.model
    def _pbx_internet_summary(self, minutes=15):
        """(attempts, text) of internet failures in the last ``minutes``."""
        since = fields.Datetime.now() - timedelta(minutes=minutes)
        rows = self.sudo().search([("source", "=", "internet"), ("last_seen", ">=", since)],
                                  order="count desc")
        total = sum(rows.mapped("count"))
        top = ", ".join(f"{r.ip} → '{r.account}' ({r.count}{', banned' if r.banned else ''})"
                        for r in rows[:5])
        return total, top
