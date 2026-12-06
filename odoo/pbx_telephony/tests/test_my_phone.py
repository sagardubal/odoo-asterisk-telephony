# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""My Phone: own calls only, the three To call lists, contacts."""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install")
class TestMyPhone(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Partner = cls.env["res.partner"]
        cls.cust_a = Partner.create({"name": "MP Customer A", "mobile": "+919991100001"})
        cls.cust_b = Partner.create({"name": "MP Customer B", "mobile": "+919991100002"})
        cls.cust_c = Partner.create({"name": "MP Customer C", "mobile": "+919991100003"})
        cls.MP = cls.env["pbx.telephony.my.phone"]
        # These tests check raw numbers; masking has its own tests (pbx_contact_mask_telephony).
        mask = cls.env.registry.get("pbx.mask.grant")
        if mask is not None:
            cls.startClassPatcher(patch.object(mask, "_mask_state", lambda self: "exempt"))

    def _call(self, user, partner, direction, disposition, minutes_ago=5, duration=0, **extra):
        when = fields.Datetime.now() - timedelta(minutes=minutes_ago)
        call = self.env["voip.call"].create(dict({
            "user_id": user.id if user else False,
            "partner_id": partner.id,
            "phone_number": partner.mobile,
            "type_call": "incoming" if direction == "inbound" else "outgoing",
            "pbx_direction": direction,
            "pbx_disposition": disposition,
            "pbx_duration": duration,
            "pbx_source": "pbx",
            "state": "terminated" if disposition == "answered" else "missed",
        }, **extra))
        # pbx_date follows create_date, which Odoo does not let us set
        self.env.cr.execute("UPDATE voip_call SET create_date = %s, pbx_date = %s WHERE id = %s",
                            (when, when, call.id))
        call.invalidate_recordset()
        return call

    def test_calls_are_own_only(self):
        mine = self._call(self.tele_user, self.cust_a, "outbound", "answered", duration=60)
        self._call(self.tele_user2, self.cust_a, "outbound", "answered", duration=30)
        res = self.MP.with_user(self.tele_user).get_calls()
        self.assertEqual([c["id"] for c in res["calls"]], [mine.id])
        self.assertEqual(res["calls"][0]["name"], "MP Customer A")
        self.assertTrue(res["calls"][0]["answered"])
        self.assertFalse(res["has_more"])

    def test_lead_hidden_without_crm_rights(self):
        lead = self.env["crm.lead"].create({"name": "MP Lead"})
        self._call(self.tele_user, self.cust_a, "outbound", "answered", duration=60,
                   pbx_lead_id=lead.id)
        MP = self.MP.with_user(self.tele_user)
        if self.env["crm.lead"].with_user(self.tele_user).has_access("read"):
            self.skipTest("test user has CRM rights in this database")
        row = MP.get_calls(search="MP")["calls"][0]
        self.assertFalse(row["lead_id"])
        self.assertFalse(MP.get_person(partner_id=self.cust_a.id)["lead_id"])

    def test_calls_filter_and_search(self):
        out = self._call(self.tele_user, self.cust_a, "outbound", "answered", duration=60)
        inb = self._call(self.tele_user, self.cust_b, "inbound", "answered", duration=20)
        MP = self.MP.with_user(self.tele_user)
        self.assertEqual([c["id"] for c in MP.get_calls("outbound")["calls"]], [out.id])
        self.assertEqual([c["id"] for c in MP.get_calls("inbound")["calls"]], [inb.id])
        self.assertEqual([c["id"] for c in MP.get_calls(search="Customer B")["calls"]], [inb.id])

    def test_retry_list(self):
        # no answer twice to A (not reached later) -> one row, 2 tries
        self._call(self.tele_user, self.cust_a, "outbound", "missed", minutes_ago=30)
        self._call(self.tele_user, self.cust_a, "outbound", "busy", minutes_ago=10)
        # no answer to B, but a colleague reached B afterwards -> no row
        self._call(self.tele_user, self.cust_b, "outbound", "missed", minutes_ago=20)
        self._call(self.tele_user2, self.cust_b, "outbound", "answered", minutes_ago=5, duration=40)
        retry = self.MP.with_user(self.tele_user).get_summary()["retry"]
        self.assertEqual([r["partner_id"] for r in retry], [self.cust_a.id])
        self.assertEqual(retry[0]["tries"], 2)

    def test_missed_and_kpis(self):
        self._call(self.tele_user, self.cust_c, "inbound", "missed", minutes_ago=15)
        self._call(self.tele_user, self.cust_c, "inbound", "missed", minutes_ago=12)
        self._call(self.tele_user, self.cust_a, "outbound", "answered", minutes_ago=3, duration=90)
        summary = self.MP.with_user(self.tele_user).get_summary()
        self.assertEqual(len(summary["missed"]), 1, "one row per number")
        self.assertEqual(summary["missed"][0]["count"], 2)
        self.assertEqual(summary["kpis"]["calls_today"], 3)
        self.assertEqual(summary["kpis"]["talk_seconds"], 90)
        self.assertEqual(summary["kpis"]["missed_open"], 1)

    def test_call_activities(self):
        call_type = self.env["mail.activity.type"].search([("category", "=", "phonecall")], limit=1)
        if not call_type:
            call_type = self.env["mail.activity.type"].create({"name": "Call", "category": "phonecall"})
        act = self.env["mail.activity"].create({
            "res_model_id": self.env["ir.model"]._get_id("res.partner"),
            "res_id": self.cust_b.id,
            "activity_type_id": call_type.id,
            "user_id": self.tele_user.id,
            "summary": "Price list",
            "date_deadline": fields.Date.today() - timedelta(days=2),
        })
        MP = self.MP.with_user(self.tele_user)
        rows = MP.get_summary()["activities"]
        self.assertEqual([r["id"] for r in rows], [act.id])
        self.assertEqual(rows[0]["number"], "+919991100002")
        self.assertGreaterEqual(rows[0]["overdue_days"], 2)
        # someone else cannot tick it off
        self.assertFalse(self.MP.with_user(self.tele_user2).done_activity(act.id))
        self.assertTrue(MP.done_activity(act.id))
        # Odoo 18 keeps done activities, archived
        self.assertFalse(act.exists() and act.active)
        self.assertFalse(MP.get_summary()["activities"])

    def test_contacts_mine_and_person(self):
        self.env["pbx.telephony.affinity"].create({
            "phone": self.cust_a.mobile, "partner_id": self.cust_a.id, "user_id": self.tele_user.id,
            "last_contact": fields.Datetime.now(), "last_direction": "outbound"})
        MP = self.MP.with_user(self.tele_user)
        mine = MP.get_contacts("mine")
        self.assertEqual([c["partner_id"] for c in mine], [self.cust_a.id])
        self.assertEqual(mine[0]["key"], f"p{self.cust_a.id}")
        everyone = MP.get_contacts("all", search="MP Customer")
        self.assertEqual({c["partner_id"] for c in everyone},
                         {self.cust_a.id, self.cust_b.id, self.cust_c.id})
        self._call(self.tele_user, self.cust_a, "outbound", "answered", duration=60)
        self._call(self.tele_user2, self.cust_a, "outbound", "answered", duration=30)
        person = MP.get_person(partner_id=self.cust_a.id)
        self.assertEqual(person["number"], "+919991100001")
        self.assertEqual(len(person["calls"]), 1, "only my calls with them")

    def test_contact_filters(self):
        tag = self.env["res.partner.category"].create({"name": "MP Reseller"})
        self.cust_b.write({"category_id": [(6, 0, tag.ids)], "user_id": self.tele_user.id})
        for i in range(5):  # a tag shows in the options from 5 contacts up
            self.env["res.partner"].create({"name": f"MP Dist {i}", "mobile": f"+91981110100{i}",
                                            "category_id": [(6, 0, tag.ids)]})
        self._call(self.tele_user, self.cust_a, "outbound", "answered", minutes_ago=60, duration=40)
        self._call(self.tele_user, self.cust_c, "outbound", "answered",
                   minutes_ago=60 * 24 * 40, duration=40)
        MP = self.MP.with_user(self.tele_user)
        # salesperson customers count as mine
        self.assertIn(self.cust_b.id, [c["partner_id"] for c in MP.get_contacts("mine")])
        options = MP.get_contact_filter_options()
        self.assertIn(tag.id, [t["id"] for t in options["tags"]])

        def ids(**f):
            return {c["partner_id"] for c in MP.get_contacts("all", search="MP Customer",
                                                              filters=f)}
        self.assertEqual(ids(kind=f"tag:{tag.id}"), {self.cust_b.id})
        self.assertEqual(ids(last="week"), {self.cust_a.id})
        self.assertEqual(ids(last="quiet"), {self.cust_c.id})
        self.assertEqual(ids(last="never"), {self.cust_b.id})
        # recent first: A (1 h ago) before C (40 days ago)
        order = [c["partner_id"] for c in MP.get_contacts("all", search="MP Customer")]
        self.assertLess(order.index(self.cust_a.id), order.index(self.cust_c.id))

    def test_lead_contacts(self):
        user = new_test_user(self.env, "mp_crm_user",
                             groups="base.group_user,sales_team.group_sale_salesman")
        lead = self.env["crm.lead"].create({"name": "MP Lead deal", "partner_name": "MP Lead Co",
                                            "mobile": "+919991100099", "user_id": user.id})
        rows = self.MP.with_user(user).get_contacts("mine", filters={"kind": "lead"})
        self.assertEqual([r["lead_id"] for r in rows], [lead.id])
        self.assertEqual(rows[0]["name"], "MP Lead Co")
        self.assertEqual(rows[0]["number"], "+919991100099")
