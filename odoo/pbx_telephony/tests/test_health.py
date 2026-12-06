# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase

GB = 1024 ** 3


def status(trunk="up", gsm=True):
    return {"ok": True, "error": "", "data": {
        "trunks": [{"name": "Plivo", "status": trunk}, {"name": "Matrix", "status": "up"}],
        "gsm": {"name": "gsm-gateway-reg", "registered": gsm, "status": "Registered" if gsm else "Rejected"},
        "endpoints": [{"number": "301", "online": True, "contacts": 2, "user_agents": ["Linphone"]}],
        "calls": [{"endpoint": "301", "peer": "+919000012345", "duration": 30, "talking": True}],
        "dnd": [],
    }}


def health(free_gb=40, pct=50, failed=0):
    return {"ok": True, "error": "", "data": {
        "disk": {"path": "/var/spool/asterisk", "free_bytes": free_gb * GB, "free_pct": pct},
        "recordings_bytes": 3 * GB, "failed_auth_15m": failed,
        "fail2ban": {"banned_total": 1}}}


DOWN = {"ok": False, "error": "The PBX connector is unreachable (ConnectTimeout).", "data": {}}


@tagged("post_install", "-at_install", "pbx_telephony")
class TestHealthAlerts(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Alert = cls.env["pbx.telephony.alert"]
        cls.Alert.search([]).unlink()
        cls.mgr2 = new_test_user(cls.env, "telmgr2", groups="base.group_user,pbx_telephony.group_manager")

    def run_at(self, now, st, he):
        breaches, checked = self.Alert._pbx_breaches(st, he)
        self.Alert._pbx_process(breaches, checked, now=now)

    def test_trunk_down_dedupe_and_resolve(self):
        t0 = fields.Datetime.now()
        self.run_at(t0, status(trunk="down"), health())
        alert = self.Alert.search([("code", "=", "trunk:Plivo")])
        self.assertEqual(alert.state, "pending")  # not yet 5 minutes
        self.assertFalse(alert.activity_ids)
        self.run_at(t0 + timedelta(minutes=5), status(trunk="down"), health())
        self.assertEqual(alert.state, "open")
        managers = alert.activity_ids.mapped("user_id")
        self.assertIn(self.manager, managers)
        self.assertIn(self.mgr2, managers)
        count = len(alert.activity_ids)
        self.run_at(t0 + timedelta(minutes=10), status(trunk="down"), health())
        self.run_at(t0 + timedelta(minutes=15), status(trunk="down"), health())
        self.assertEqual(self.Alert.search_count([("code", "=", "trunk:Plivo")]), 1)  # no spam
        self.assertEqual(len(alert.activity_ids), count)
        # connector down: cannot check trunks -> trunk alert stays open
        self.run_at(t0 + timedelta(minutes=20), DOWN, DOWN)
        self.assertEqual(alert.state, "open")
        self.run_at(t0 + timedelta(minutes=25), status(), health())
        self.assertEqual(alert.state, "resolved")
        self.assertFalse(alert.activity_ids)
        self.assertIn("Resolved automatically", " ".join(alert.message_ids.mapped("body")))
        # a short blip never becomes an alert
        self.run_at(t0 + timedelta(minutes=30), status(gsm=False), health())
        gsm = self.Alert.search([("code", "=", "gsm")])
        self.assertEqual(gsm.state, "pending")
        self.run_at(t0 + timedelta(minutes=31), status(), health())
        self.assertFalse(gsm.exists())

    def test_connector_disk_logins(self):
        t0 = fields.Datetime.now()
        self.run_at(t0, DOWN, DOWN)
        conn = self.Alert.search([("code", "=", "connector")])
        self.assertEqual(conn.state, "pending")
        self.run_at(t0 + timedelta(minutes=10), DOWN, DOWN)
        self.assertEqual(conn.state, "open")
        # the alert counts failed logins from INTERNET addresses
        # (Failed Logins rows), not the connector's raw count
        Fail = self.env["pbx.telephony.login.failure"]
        now = fields.Datetime.now()
        Fail.create([
            {"hour": now.replace(minute=0, second=0, microsecond=0), "ip": "45.1.2.3",
             "account": "100", "event": "InvalidAccountID", "count": 25, "source": "internet",
             "first_seen": now, "last_seen": now},
            {"hour": now.replace(minute=0, second=0, microsecond=0), "ip": "10.0.9.2",
             "account": "heartbeat", "event": "InvalidAccountID", "count": 500, "source": "gateway",
             "first_seen": now, "last_seen": now},
        ])
        self.run_at(t0 + timedelta(minutes=15), status(), health(free_gb=4, pct=40, failed=999))
        self.assertEqual(conn.state, "resolved")
        disk = self.Alert.search([("code", "=", "disk")])
        logins = self.Alert.search([("code", "=", "logins")])
        self.assertEqual((disk.state, logins.state), ("open", "open"))  # immediate
        self.assertIn("25 failed logins from the internet", logins.message)
        self.assertIn("45.1.2.3", logins.message)
        # never e-mailed: no recipients on the message, no assignment mail
        mails = self.env["mail.mail"].sudo().search([("model", "=", "pbx.telephony.alert"),
                                                     ("res_id", "in", (disk | logins).ids)])
        self.assertFalse(mails)
        self.assertFalse(logins.message_ids.mapped("partner_ids"))
        Fail.search([]).unlink()
        self.run_at(t0 + timedelta(minutes=20), status(), health(free_gb=40, pct=10))
        self.assertEqual(disk.state, "open")  # 10 % < 15 %
        self.assertEqual(logins.state, "resolved")

    def test_cron_and_phone_board(self):
        Snap = type(self.env["pbx.telephony.pbx.snapshot"])
        answers = {"status": status(), "health": health()}
        with patch.object(Snap, "_pbx_get", lambda s, kind, max_age=10: dict(
                answers[kind], fetched_at=fields.Datetime.now(), last_ok_at=fields.Datetime.now())):
            self.Alert._cron_pbx_health()
            board = self.env["pbx.telephony.extension"].with_user(self.manager).pbx_phone_board()
        self.assertFalse(self.Alert.search([("state", "=", "open")]))
        self.assertTrue(board["ok"])
        self.assertEqual(board["trunks"][0]["name"], "Plivo")

    def test_snapshot_cache(self):
        Api = type(self.env["pbx.telephony.pbx.api"])
        calls = []

        def fake(s, method, path, payload=None, params=None, timeout=15):
            calls.append(path)
            return status()["data"]

        Snap = self.env["pbx.telephony.pbx.snapshot"]
        Snap.search([]).unlink()
        with patch.object(Api, "_pbx_call", fake):
            a = Snap._pbx_get("status", max_age=10)
            b = Snap._pbx_get("status", max_age=10)
        self.assertEqual(calls, ["/pbx/status"])
        self.assertTrue(a["ok"] and b["ok"])
        self.env["pbx.telephony.extension"].with_context(active_test=False).search([("number", "=", "301")]).unlink()
        ext = self.env["pbx.telephony.extension"].create({"number": "301", "name": "Tele One"})
        self.assertEqual((ext.online_status, ext.online_contacts), ("online", 2))
