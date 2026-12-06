# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""agent legs / duplicates and the telecaller dashboard."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestTelecaller(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.dept = cls.env["hr.department"].create({"name": "TC Telecalling"})
        cls.alice = new_test_user(cls.env, "tc_nidhi", groups="base.group_user", name="TC Alice")
        cls.env["hr.employee"].create({"name": "TC Alice", "user_id": cls.alice.id,
                                       "department_id": cls.dept.id})
        cls.env["pbx.telephony.person"].with_context(pbx_no_push=True, pbx_no_sync=True).create(
            {"user_id": cls.alice.id})
        tz = ZoneInfo(cls.env["pbx.telephony.router"]._pbx_tz())
        cls.day = datetime.now(tz).date()
        cls.noon = datetime.combine(cls.day, time(12, 0), tzinfo=tz).astimezone(
            ZoneInfo("UTC")).replace(tzinfo=None)
        # before local noon "noon" was in the future and the "today"
        # dashboard (which ends now) left the calls out, so the test failed every
        # morning. Use a moment that has passed today (calls add up to 40 min).
        day_start = datetime.combine(cls.day, time.min, tzinfo=tz).astimezone(
            ZoneInfo("UTC")).replace(tzinfo=None)
        now = datetime.now(ZoneInfo("UTC")).replace(tzinfo=None)
        cls.noon = max(day_start, min(cls.noon, now - timedelta(minutes=45)))

    def _c2c(self, minute, number, disposition, status="customer:unknown", duration=0, ring=10):
        """A click-to-call as production logs it: the customer leg (outbound,
        click_to_call) and the Odoo phone's 'incoming' agent leg."""
        Call = self.env["voip.call"].sudo()
        when = self.noon + timedelta(minutes=minute)
        real = Call.create({"user_id": self.alice.id, "pbx_source": "click_to_call",
                            "pbx_direction": "outbound", "start_date": when,
                            "phone_number": "+91" + number, "pbx_disposition": disposition,
                            "pbx_c2c_status": status, "pbx_duration": duration,
                            "pbx_ring_seconds": ring,
                            "state": "terminated" if disposition == "answered" else "aborted"})
        leg = Call.create({"user_id": self.alice.id, "pbx_source": "softphone",
                           "pbx_direction": "inbound", "type_call": "incoming",
                           "start_date": when + timedelta(seconds=2), "phone_number": "0" + number,
                           "pbx_disposition": "answered", "state": "terminated", "pbx_duration": 30})
        return real, leg

    def test_legs_flagged_and_counts_exact(self):
        Call = self.env["voip.call"].sudo()
        a, a_leg = self._c2c(0, "9800000001", "answered", duration=90)
        b, b_leg = self._c2c(5, "9800000002", "missed")
        c, _c_leg = self._c2c(6, "9800000003", "busy", status="customer:busy")
        cong, _d_leg = self._c2c(7, "9800000004", False, status="customer:congestion", ring=0)
        e, _e_leg = self._c2c(8, "9800000005", False, status="desk:failed", ring=0)
        f, _f_leg = self._c2c(30, "9800000002", "answered", duration=20)  # b reached later
        # a real customer calling in (PBX), answered on the Odoo phone (its copy too)
        inbound = Call.create({"user_id": self.alice.id, "pbx_source": "pbx", "pbx_direction": "inbound",
                               "start_date": self.noon + timedelta(minutes=40),
                               "phone_number": "+919800000009", "pbx_disposition": "missed",
                               "state": "missed"})
        copy = Call.create({"user_id": self.alice.id, "pbx_source": "softphone", "pbx_direction": "inbound",
                            "type_call": "incoming", "start_date": self.noon + timedelta(minutes=40, seconds=1),
                            "phone_number": "09800000009", "pbx_disposition": "missed", "state": "missed"})
        self.assertTrue(a_leg.pbx_is_leg)
        self.assertEqual(a_leg.pbx_leg_of_id, a)
        self.assertTrue(b_leg.pbx_is_leg and copy.pbx_is_leg)
        self.assertFalse(a.pbx_is_leg or inbound.pbx_is_leg)
        self.assertEqual(copy.pbx_is_missed, 0)  # a leg is never a missed call
        self.assertEqual(inbound.pbx_is_missed, 1)

        d = self.env["pbx.telephony.report"].get_telecaller_dashboard(
            "custom", str(self.day), str(self.day), department_id=self.dept.id)
        k = d["kpis"]
        self.assertEqual(k["attempted"], 6)
        self.assertEqual(k["connected"], 4)  # a, b, c, f (d congestion, e agent not reached)
        self.assertEqual(k["answered"], 2)
        self.assertEqual(k["talk"], 110)
        self.assertEqual((k["received"], k["missed"]), (1, 1))
        self.assertEqual(d["legs_excluded"], 7)
        ids = d["node_ids"]
        self.assertEqual(set(ids["agent"]), {e.id})
        self.assertEqual(set(ids["not_connected"]), {cong.id})
        self.assertIn(b.id, ids["reached_later"])
        self.assertIn(c.id, ids["not_reached"])
        self.assertEqual(set(ids["talk_long"]), {a.id})
        # Sankey links add up: every node's in-flow equals its value
        nodes = {n["id"]: n["value"] for n in d["outbound"]["nodes"]}
        inflow = {}
        for link in d["outbound"]["links"]:
            inflow[link["target"]] = inflow.get(link["target"], 0) + link["value"]
        for key, value in inflow.items():
            self.assertEqual(value, nodes[key], key)
        self.assertEqual(d["rows"][0]["name"], "TC Alice")

    def test_main_dashboard_counts_once(self):
        self._c2c(0, "9800000011", "answered", duration=60)
        data = self.env["pbx.telephony.report"].get_dashboard(
            "today", False, {"user_id": self.alice.id})
        self.assertEqual((data["kpis"]["inbound"], data["kpis"]["outbound"]), (0, 1))

    def test_unique_numbers_and_access(self):
        self._c2c(0, "9800000021", "missed")
        self._c2c(3, "9800000021", "answered", duration=15)
        self._c2c(4, "9800000022", "busy", status="customer:busy")
        Report = self.env["pbx.telephony.report"]
        d = Report.get_telecaller_dashboard("custom", str(self.day), str(self.day),
                                            department_id=self.dept.id)
        self.assertEqual(d["kpis"]["attempted"], 3)
        self.assertEqual(d["kpis"]["unique_numbers"], 2)
        # dashboards are for the dashboard group only
        with self.assertRaises(AccessError):
            Report.with_user(self.alice).get_telecaller_dashboard("today")
        with self.assertRaises(AccessError):
            Report.with_user(self.alice).get_timeline(str(self.day))

    def test_report_indexes_exist(self):
        self.env.cr.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'voip_call'")
        names = {r[0] for r in self.env.cr.fetchall()}
        self.assertIn("voip_call_pbx_phone_idx", names)
        self.assertIn("voip_call_pbx_real_date_idx", names)
