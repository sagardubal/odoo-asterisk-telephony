# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import timedelta

from odoo import fields
from odoo.tests import tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestCallEvent(PbxTelephonyCase):
    def _event(self, **kw):
        payload = {
            "event": "answered",
            "direction": "inbound",
            "caller": "9000012345",
            "did": self.did_shared.number,
            "extension": "301",
            "duration": "45",
            "uniqueid": "1700000000.1",
        }
        payload.update(kw)
        return self.Router.record_call_event(payload)

    def test_answered_long_call_creates_affinity(self):
        res = self._event()
        self.assertTrue(res["ok"])
        aff = self.Affinity.browse(res["affinity_id"])
        self.assertEqual(aff.user_id, self.tele_user)
        self.assertEqual(aff.partner_id, self.customer)
        self.assertEqual(aff.team_id, self.team_tele)
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.state, "terminated")
        self.assertEqual(call.pbx_duration, 45)
        self.assertEqual(call.pbx_did_id, self.did_shared)
        self.assertEqual(call.partner_id, self.customer)

    def test_staff_number_creates_no_affinity(self):
        self.env["hr.employee"].create({"name": "Staff Mobile", "mobile_phone": "+91 90000 12345"})
        res = self._event()
        self.assertTrue(res["ok"])
        self.assertFalse(res["affinity_id"])

    def test_short_call_ignored(self):
        # inbound answered but shorter than the minimum talk time
        res = self._event(duration="12")
        self.assertFalse(res["affinity_id"])
        self.assertFalse(self.Affinity.search([("phone", "=", self.phone)]))

    def test_outbound_counts(self):
        res = self._event(direction="outbound", extension="201", uniqueid="x2")
        self.assertEqual(self.Affinity.browse(res["affinity_id"]).last_direction, "outbound")
        route = self.Affinity.resolve_owner(self.phone, self.did_care.number)
        self.assertEqual(route["owner_user_id"], self.sales_user.id)

    def test_idempotent(self):
        first = self._event()
        second = self._event()
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(first["call_id"], second["call_id"])
        self.assertEqual(self.Affinity.browse(first["affinity_id"]).contact_count, 1)

    def test_missed_creates_activity_for_owner(self):
        self._touch(self.sales_user, days_ago=10)
        res = self._event(event="missed", duration="0", extension="", uniqueid="m1")
        activity = self.env["mail.activity"].browse(res["activity_id"])
        self.assertEqual(activity.user_id, self.sales_user)
        self.assertEqual(activity.res_model, "res.partner")
        self.assertEqual(activity.res_id, self.customer.id)
        self.assertEqual(activity.activity_type_id.category, "phonecall")
        # a second missed call re-uses the open activity
        res2 = self._event(event="after_hours", duration="0", extension="", uniqueid="m2")
        self.assertEqual(res2["activity_id"], activity.id)

    def test_missed_call_back_goes_to_the_party_salesperson(self):
        # the party's POC gets the call-back even when another colleague's line was dialled
        self.customer.user_id = self.tele_user
        res = self._event(event="missed", duration="0", extension="", uniqueid="m8", did=self.did_dedicated.number)
        activity = self.env["mail.activity"].browse(res["activity_id"])
        self.assertEqual(activity.user_id, self.tele_user)
        self.assertEqual(self.env["voip.call"].browse(res["call_id"]).user_id, self.sales_user)  # the line owner still logs the call

    def test_missed_unknown_caller_on_dedicated_did(self):
        res = self._event(
            event="missed", caller="9111111111", did=self.did_dedicated.number,
            extension="", uniqueid="m3",
        )
        activity = self.env["mail.activity"].browse(res["activity_id"])
        self.assertEqual(activity.user_id, self.sales_user)
        self.assertEqual(activity.res_model, "voip.call")
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.state, "missed")
        self.assertEqual(call.user_id, self.sales_user)

    # ------------------------------------------------------------------
    # unanswered calls set the owner too
    # ------------------------------------------------------------------
    def test_unanswered_outbound_sets_owner(self):
        res = self._event(event="missed", direction="outbound", extension="201", duration="0",
                          uniqueid="o1")
        aff = self.Affinity.browse(res["affinity_id"])
        self.assertEqual((aff.user_id, aff.last_direction), (self.sales_user, "outbound"))
        # the customer's call-back rings the agent who called them
        route = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(route["owner_user_id"], self.sales_user.id)

    def test_short_answered_outbound_sets_owner(self):
        res = self._event(direction="outbound", extension="201", duration="3", uniqueid="o2")
        self.assertEqual(self.Affinity.browse(res["affinity_id"]).user_id, self.sales_user)

    def test_missed_inbound_to_one_person_sets_owner(self):
        res = self._event(event="missed", duration="0", extension="", uniqueid="m5", rang=["201"])
        self.assertEqual(self.Affinity.browse(res["affinity_id"]).user_id, self.sales_user)
        route = self.Affinity.resolve_owner(self.phone, self.did_shared.number)
        self.assertEqual(route["owner_user_id"], self.sales_user.id)

    def test_missed_inbound_on_a_shared_line_sets_no_owner(self):
        res = self._event(event="missed", duration="0", extension="", uniqueid="m6")
        self.assertFalse(res["affinity_id"])
        self.assertFalse(self.Affinity.search([("phone", "=", self.phone)]))

    def test_answered_only_setting_keeps_the_old_rule(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "pbx_telephony.affinity_answered_only", "True")
        res = self._event(event="missed", direction="outbound", extension="201", duration="0",
                          uniqueid="o3")
        self.assertFalse(res["affinity_id"])
        res = self._event(event="missed", duration="0", extension="", uniqueid="m7", rang=["201"])
        self.assertFalse(res["affinity_id"])
        self.assertFalse(self.Affinity.search([("phone", "=", self.phone)]))

    def test_softphone_unanswered_outbound_sets_owner(self):
        call = self.env["voip.call"].with_user(self.tele_user).create(
            {"phone_number": "+91 90000 12345", "type_call": "outgoing"})
        call._pbx_touch_affinity()
        aff = self.Affinity.search([("phone", "=", self.phone), ("user_id", "=", self.tele_user.id)])
        self.assertEqual(aff.last_direction, "outbound")

    def test_bad_event(self):
        self.assertFalse(self._event(event="nonsense")["ok"])

    def test_softphone_terminate_touches_affinity(self):
        start = fields.Datetime.now() - timedelta(seconds=90)
        call = self.env["voip.call"].with_user(self.tele_user).create(
            {"phone_number": "+91 90000 12345", "type_call": "outgoing"}
        )
        call.start_date = start
        call.with_user(self.tele_user).terminate_call()
        aff = self.Affinity.search([("phone", "=", self.phone), ("user_id", "=", self.tele_user.id)])
        self.assertTrue(aff)
        self.assertEqual(aff.last_direction, "outbound")

    def test_pbx_event_links_softphone_call(self):
        call = self.env["voip.call"].with_user(self.tele_user).create(
            {"phone_number": "9000012345", "type_call": "outgoing"}
        )
        res = self._event(
            direction="outbound",
            start=fields.Datetime.to_string(fields.Datetime.now()),
            uniqueid="link1",
        )
        self.assertEqual(res["call_id"], call.id)
        self.assertEqual(call.pbx_pbx_uniqueid, "link1")
