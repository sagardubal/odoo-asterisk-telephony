# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""an unknown-recent caller rings the owner of their record
(CRM lead Salesperson) instead of the whole team."""

from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestOwnerRouting(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.lead = cls.env["crm.lead"].create(
            {"name": "Owner Routing Grocery", "phone": "+91 90000 77777", "user_id": cls.tele_user2.id})

    def test_lead_salesperson_gets_the_call(self):
        res = self.Router.resolve("9000077777", self.did_shared.number)
        self.assertEqual((res["target_type"], res["extension"]), ("user", "302"))
        self.assertEqual(res["owner_user_id"], self.tele_user2.id)
        self.assertEqual(res["reason"], "owner_lead")
        # no answer: the team queue as before
        self.assertTrue(res["fallback_queue"])

    def test_recent_contact_still_wins(self):
        self._touch(self.sales_user, 2, phone="+919000077777")
        res = self.Router.resolve("9000077777", self.did_shared.number)
        self.assertEqual((res["owner_user_id"], res["reason"]), (self.sales_user.id, "affinity"))

    def test_owner_who_cannot_be_rung_is_skipped(self):
        nophone = new_test_user(self.env, "owner_nophone", groups="base.group_user")
        self.lead.user_id = nophone
        res = self.Router.resolve("9000077777", self.did_shared.number)
        self.assertEqual((res["target_type"], res["reason"]), ("team", "did_shared"))
        self.lead.user_id = False
        res = self.Router.resolve("9000077777", self.did_shared.number)
        self.assertEqual(res["reason"], "did_shared")

    def test_missed_call_belongs_to_the_owner_only(self):
        res = self.Router.record_call_event({
            "uniqueid": "own-1", "disposition": "missed", "direction": "inbound",
            "caller": "+919000077777", "did": self.did_shared.number})
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.user_id, self.tele_user2)
        # a team-mate no longer sees it in their list
        Call = self.env["voip.call"]
        self.assertTrue(Call.with_user(self.tele_user2).search_count([("id", "=", call.id)]))
        self.assertFalse(Call.with_user(self.tele_user).search_count([("id", "=", call.id)]))


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPickupGroups(PbxTelephonyCase):
    def test_groups_by_phone_user_department(self):
        Person = self.env["pbx.telephony.person"].with_context(pbx_no_push=True, pbx_no_sync=True)
        dept = self.env["hr.department"].create({"name": "PG Sales"})
        other = self.env["hr.department"].create({"name": "PG Lab"})
        vera = new_test_user(self.env, "pg_vera", groups="base.group_user", name="PG Vera")
        Person.create({"name": "PG Vera", "user_id": vera.id, "department_id": dept.id,
                       "analog_number": "832", "odoo_number": "99832", "linphone_number": "98832"})
        Person.create({"name": "PG Abe", "department_id": dept.id, "voip_number": "848"})
        Person.create({"name": "PG Victor", "department_id": other.id, "voip_number": "861"})
        groups = {g["name"]: g["members"] for g in self.Router.export_directory()["pickup_groups"]}
        self.assertEqual(groups["PG Sales"], [
            {"name": "PG Abe", "devices": ["848"]},
            {"name": "PG Vera", "devices": ["832", "99832"]},  # no mobile app
        ])
        self.assertEqual(groups["PG Lab"], [{"name": "PG Victor", "devices": ["861"]}])
