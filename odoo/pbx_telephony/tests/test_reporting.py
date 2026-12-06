# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import datetime, timedelta

from odoo.tests import tagged

from .common import PbxTelephonyCase, public_recordings


@tagged("post_install", "-at_install", "pbx_telephony")
class TestCdrReporting(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Business hours Mon-Fri 09:00-18:00 IST
        cls.calendar = cls.env["resource.calendar"].create(
            {
                "name": "Example office",
                "tz": "Asia/Kolkata",
                "attendance_ids": [(5, 0, 0)]
                + [
                    (0, 0, {"name": f"d{d}", "dayofweek": str(d), "hour_from": 9,
                            "hour_to": 18, "day_period": "morning"})
                    for d in range(5)
                ],
            }
        )
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.business_calendar_id", str(cls.calendar.id))
        icp.set_param("pbx_telephony.callback_hours", "24")
        cls.lead = cls.env["crm.lead"].create(
            {"name": "Bulk order", "partner_id": cls.customer.id, "type": "opportunity"}
        )
        # Monday 2026-09-21 11:00 IST = 05:30 UTC
        cls.t0 = datetime(2026, 9, 21, 5, 30)

    def _cdr(self, **kw):
        payload = {
            "uniqueid": kw.pop("uniqueid", f"L{self._n()}"),
            "direction": "inbound",
            "caller": "9000012345",
            "did": self.did_shared.number,
            "trunk": "PJSIP/Plivo",
            "extension": "301",
            "answered": "1",
            "disposition": "ANSWERED",
            "duration": "95",
            "ring_seconds": "7",
            "start": self.t0.strftime("%Y-%m-%d %H:%M:%S"),
            "recording": "2026/09/21/in-9876520004-9000012345-20260921-110000-1726897800.1.wav",
            "queue": "",
            "tags": "",
        }
        payload.update(kw)
        res = self.Router.record_call_event(payload)
        self.assertTrue(res["ok"], res)
        return self.env["voip.call"].browse(res["call_id"])

    _counter = 0

    def _n(self):
        type(self)._counter += 1
        return self._counter

    def test_inbound_answered_fields_and_links(self):
        public_recordings(self.env, self.tele_user)
        call = self._cdr()
        self.assertEqual(call.pbx_direction, "inbound")
        self.assertEqual(call.pbx_disposition, "answered")
        self.assertEqual(call.pbx_line, "plivo")
        self.assertEqual(call.user_id, self.tele_user)
        self.assertEqual(call.pbx_team_id, self.team_tele)
        self.assertEqual(call.pbx_ring_seconds, 7)
        self.assertEqual(call.pbx_duration, 95)
        self.assertTrue(call.pbx_has_recording)
        self.assertFalse(call.pbx_after_hours)
        self.assertEqual(call.partner_id, self.customer)
        self.assertEqual(call.pbx_lead_id, self.lead)
        self.assertEqual(call.pbx_answered_pct, 100)
        self.assertEqual(call.pbx_is_missed, 0)
        # logged on partner and lead chatter with a recording link
        # (a "Call" card: direction · result · talk time)
        for record in (self.customer, self.lead):
            msg = record.message_ids[:1]
            self.assertIn("1m 35s", msg.body)
            self.assertIn(f"/pbx_telephony/recording/{call.id}", msg.body)

    def test_after_hours_from_calendar(self):
        sunday = datetime(2026, 9, 20, 5, 30)  # Sunday 11:00 IST
        night = datetime(2026, 9, 21, 15, 30)  # Monday 21:00 IST
        for when in (sunday, night):
            call = self._cdr(start=when.strftime("%Y-%m-%d %H:%M:%S"), answered="0",
                             disposition="NO ANSWER", duration="0")
            self.assertTrue(call.pbx_after_hours, when)
        self.assertFalse(self._cdr().pbx_after_hours)
        # explicit flag wins
        self.assertTrue(self._cdr(after_hours="1").pbx_after_hours)

    def test_missed_voicemail_and_callbacks(self):
        missed = self._cdr(answered="0", disposition="NO ANSWER", duration="0",
                           extension="", recording="")
        vm = self._cdr(answered="0", disposition="voicemail", duration="0", extension="",
                       start=(self.t0 + timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertEqual(missed.pbx_is_missed, 1)
        self.assertEqual(vm.pbx_is_missed, 1)
        self.assertEqual(vm.pbx_disposition, "voicemail")
        self.assertFalse(missed.pbx_called_back)
        # agent calls back 40 minutes later (outbound attempt counts)
        back = self._cdr(direction="outbound", answered="0", disposition="BUSY",
                         duration="0", extension="301", did="",
                         start=(self.t0 + timedelta(minutes=40)).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertEqual(back.state, "aborted")
        self.assertEqual(back.pbx_is_missed, 0)
        for m in (missed, vm):
            self.assertEqual(m.pbx_callback_call_id, back)
            self.assertTrue(m.pbx_called_back)
            self.assertEqual(m.pbx_callback_1h_pct, 100)
            self.assertEqual(m.pbx_callback_same_day_pct, 100)
        self.assertEqual(missed.pbx_callback_minutes, 40)

    def test_late_callback_outside_window(self):
        missed = self._cdr(answered="0", disposition="NO ANSWER", duration="0")
        self._cdr(direction="outbound", extension="301",
                  start=(self.t0 + timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S"))
        self.assertTrue(missed.pbx_callback_call_id)
        self.assertFalse(missed.pbx_called_back)
        self.assertEqual(missed.pbx_callback_1h_pct, 0)
        self.assertEqual(missed.pbx_callback_same_day_pct, 0)

    def test_gsm_matrix_internal(self):
        gsm = self._cdr(trunk="", tags="GSM-9876520005", did="")
        self.assertEqual(gsm.pbx_line, "gsm")
        matrix = self._cdr(direction="outbound", trunk="PJSIP/Matrix", did="")
        self.assertEqual(matrix.pbx_line, "matrix")
        internal = self._cdr(direction="internal", caller="101", callee="102", trunk="",
                             did="", extension="101")
        self.assertEqual(internal.pbx_line, "internal")
        self.assertEqual(internal.phone_number, "101")
        self.assertFalse(internal.partner_id)
        self.assertFalse(
            self.Affinity.search([("last_call_id", "=", internal.id)])
        )

    def test_record_rules_and_dashboard(self):
        mine = self._cdr(extension="301")
        other = self._cdr(extension="201")
        Call = self.env["voip.call"]
        self.assertEqual(Call.with_user(self.tele_user).search([("id", "in", (mine | other).ids)]), mine)
        self.assertEqual(len(Call.with_user(self.manager).search([("id", "in", (mine | other).ids)])), 2)
        # the dashboard only counts what the user may see
        (mine | other).write({"pbx_date": datetime.now() - timedelta(minutes=5)})
        agent = self.env["pbx.telephony.report"].with_user(self.tele_user).get_dashboard("today")
        boss = self.env["pbx.telephony.report"].with_user(self.manager).get_dashboard("today")
        self.assertEqual(agent["kpis"]["inbound"], 1)
        self.assertGreaterEqual(boss["kpis"]["inbound"], 2)
        self.assertFalse(agent["is_manager"])
        self.assertIn(self.tele_user.id, [a["user_id"] for a in boss["agents"]])
        tele = self.env["pbx.telephony.report"].with_user(self.manager).get_dashboard(
            "today", team_id=self.team_tele.id
        )
        self.assertEqual(tele["kpis"]["inbound"], 1)
        self.assertEqual(tele["kpis"]["answered_pct"], 100)
        self.assertTrue(any(d["did_id"] == self.did_shared.id for d in boss["dids"]))
        self.assertTrue(boss["top_callers"])

    def test_retired_did_usage_visible(self):
        self.did_shared._pbx_set_state("retired", "old number")
        call = self._cdr()
        call.pbx_date = datetime.now() - timedelta(minutes=1)
        data = self.env["pbx.telephony.report"].with_user(self.manager).get_dashboard("today")
        row = next(d for d in data["dids"] if d["did_id"] == self.did_shared.id)
        self.assertEqual(row["state"], "retired")

    def test_queues_export(self):
        data = self.Router.export_queues()
        tele = next(q for q in data["queues"] if q["queue_extension"] == "410")
        self.assertEqual({m["extension"] for m in tele["members"]}, {"301", "302"})
        self.assertEqual(data["default_queue"], "499")

    def test_route_returns_owner_name(self):
        self._touch(self.tele_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["owner_name"], self.tele_user.name)
