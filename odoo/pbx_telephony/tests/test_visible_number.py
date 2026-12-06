# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""One visible number per person: the Odoo
phone (browser extension) of someone with a desk number presents the desk
number as internal caller ID and is not listed as a number of its own."""

from contextlib import contextmanager
from unittest.mock import patch

from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase
from .test_extensions import FakePbx

NUMBERS = ["117", "177", "99177", "991171", "991172", "119", "338", "179"]


@tagged("post_install", "-at_install", "pbx_telephony")
class TestVisibleNumber(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Person = cls.env["pbx.telephony.person"]
        cls.Ext = cls.env["pbx.telephony.extension"]
        Device = cls.env["pbx.telephony.device"].with_context(active_test=False)
        # a live copy may hold real records with these numbers
        cls.Person.with_context(active_test=False).search(
            ["|", "|", "|", ("voip_number", "in", NUMBERS), ("odoo_number", "in", NUMBERS),
             ("analog_number", "in", NUMBERS), ("linphone_number", "in", NUMBERS)]).unlink()
        Device.search([("extension", "in", NUMBERS)]).unlink()
        cls.Ext.with_context(active_test=False).search([("number", "in", NUMBERS)]).unlink()
        users = cls.env["res.users"].with_context(active_test=False)
        users.search([("pbx_extension", "in", NUMBERS)]).write({"pbx_extension": False})
        users.search([("voip_username", "in", NUMBERS)]).write({"voip_username": False})
        mk = lambda login, name: new_test_user(cls.env, login, groups="base.group_user", name=name)  # noqa: E731
        cls.carol = mk("vn_carol", "Carol Example")
        cls.dev = mk("vn_dev", "Grace Sample")
        cls.erin = mk("vn_erin", "Erin Sample")
        cls.hank = mk("vn_hank", "Hank Vale")
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://pbx.test:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")

    @contextmanager
    def pbx(self, rows=None, old=False):
        fake = FakePbx(rows or [])
        fake.old = old
        Api = type(self.env["pbx.telephony.pbx.api"])
        with patch.object(Api, "_pbx_list_extensions", lambda s, number=None: fake.list(number)), \
                patch.object(Api, "_pbx_apply", lambda s, actions: fake.apply(actions)):
            yield fake

    def _people(self):
        with self.pbx() as fake:
            carol = self.Person.create({"user_id": self.carol.id, "voip_number": "177",
                                        "odoo_number": "99177"})
            # shared desk 117 for Grace and Erin, each with an own Odoo phone
            dev = self.Person.create({"user_id": self.dev.id, "voip_number": "117",
                                      "odoo_number": "991171"})
            erin = self.Person.create({"user_id": self.erin.id, "voip_number": "117",
                                        "odoo_number": "991172"})
            # Odoo phone 119 + Matrix analog 338, no desk
            hank = self.Person.create({"user_id": self.hank.id, "odoo_number": "119",
                                          "analog_number": "338"})
        return fake, carol, dev, erin, hank

    # ------------------------------------------------------------------
    def test_caller_id_pushed(self):
        fake, carol, dev, erin, hank = self._people()
        creates = {a["number"]: a for req in fake.requests for a in req if a["action"] == "create"}
        self.assertEqual(creates["99177"]["cid_number"], "177")
        self.assertEqual(creates["991171"]["cid_number"], "117")
        self.assertEqual(creates["119"]["cid_number"], "", "no desk: keeps its own number")
        self.assertNotIn("cid_number", creates["177"], "desk phones are left alone")
        self.assertEqual((carol.odoo_ext_id.cid_number, carol.odoo_ext_id.pbx_cid_number),
                         ("177", "177"))
        self.assertEqual(carol.odoo_ext_id.pbx_state, "synced")
        self.assertFalse(hank.odoo_ext_id.cid_number)
        # the desk number changes: the Odoo phone follows, in the same push
        with self.pbx(list(fake.ext.values())) as fake2:
            carol.voip_number = "179"
        acts = {(a["action"], a["number"]): a for a in fake2.requests[-1]}
        self.assertEqual(acts[("update", "99177")]["cid_number"], "179")
        self.assertEqual(carol.odoo_ext_id.pbx_cid_number, "179")
        # no desk any more: back to its own number
        with self.pbx(list(fake2.ext.values())) as fake3:
            carol.voip_number = False
        self.assertEqual(fake3.ext["99177"]["cid_number"], "")
        self.assertFalse(carol.odoo_ext_id.cid_number or carol.odoo_ext_id.pbx_cid_number)
        log = self.env["pbx.telephony.audit"].search(
            [("number", "=", "99177"), ("field_name", "=", "cid_number")])
        self.assertTrue(log)

    def test_old_connector_flags_the_caller_id(self):
        with self.pbx(old=True):
            carol = self.Person.create({"user_id": self.carol.id, "voip_number": "177",
                                        "odoo_number": "99177"})
        ext = carol.odoo_ext_id
        self.assertTrue(ext.on_pbx)
        self.assertEqual(ext.pbx_state, "error")
        self.assertIn("connector is too old", ext.pbx_error)
        self.assertEqual(carol.voip_ext_id.pbx_state, "synced")
        # connector updated: Push sends the caller ID again
        with self.pbx(old=False) as fake:
            fake.ext["99177"] = {"number": "99177", "name": ext.name}
            ext._pbx_push()
        self.assertEqual(fake.requests[-1][0]["cid_number"], "177")
        self.assertEqual((ext.pbx_state, ext.pbx_cid_number), ("synced", "177"))

    def test_hidden_from_lists(self):
        __, carol, dev, erin, hank = self._people()
        hidden = self.Person._pbx_hidden_numbers()
        mine = {k: v for k, v in hidden.items() if k in NUMBERS}  # a live copy has its own
        self.assertEqual(mine, {"99177": "177", "991171": "117", "991172": "117"})
        # Odoo phone Contacts
        listed = {r["number"] for r in self.env["res.partner"].with_user(self.dev).pbx_phone_directory()}
        self.assertTrue({"177", "117", "119"} <= listed, listed)
        self.assertFalse(listed & set(hidden), listed)
        # LDAP phone book
        data = self.env["pbx.telephony.router"].export_directory()
        numbers = {n for p in data["people"] for n in p.get("phones") or [p["ext"]]}
        self.assertFalse(numbers & set(hidden), numbers)
        self.assertIn("119", numbers, "an Odoo phone that is the only phone number stays")
        # colleague search in the Odoo phone
        Partner = self.env["res.partner"].with_user(self.dev)
        self.carol.voip_username = "99177"  # a user found by the browser login only
        self.carol.pbx_extension = False
        found = Partner._pbx_colleague_contacts("Carol")
        self.assertEqual([c["landlineNumber"] for c in found if c["id"] == self.carol.partner_id.id],
                         ["177"])
        self.assertFalse([c for c in Partner._pbx_colleague_contacts("9917")
                          if c["landlineNumber"].startswith("9917")])
        # Phone Users list: the Odoo phone column is hidden by default
        arch = self.env.ref("pbx_telephony.pbx_person_view_list").arch
        self.assertIn('name="odoo_number" string="Odoo phone" optional="hide"', arch)

    def test_cdr_credits_the_person_and_redial_uses_the_desk(self):
        __, carol, dev, erin, __ = self._people()
        Router = self.env["pbx.telephony.router"]
        Call = self.env["voip.call"]
        # Grace's Odoo phone calls Carol: caller ID 117 (the shared desk), the
        # channel names the browser endpoint -> Grace, not Erin
        res = Router.record_call_event({
            "uniqueid": "VN-1", "direction": "internal", "caller": "117", "callee": "177",
            "endpoint": "991171", "extension": "117", "answered": 1, "duration": 30,
        })
        call = Call.browse(res["call_id"])
        self.assertEqual(call.user_id, self.dev)
        self.assertEqual((call.phone_number, call.pbx_callee), ("117", "177"))
        # an old CDR (before the caller ID change) with the raw browser number
        res = Router.record_call_event({
            "uniqueid": "VN-2", "direction": "internal", "caller": "991172", "callee": "177",
            "endpoint": "991172", "extension": "117", "answered": 0,
        })
        call2 = Call.browse(res["call_id"])
        self.assertEqual(call2.user_id, self.erin)
        self.assertEqual(call2.phone_number, "117")
        self.assertIn("991172", call2.pbx_party_numbers)
        # history rows created earlier still holding 99177
        old = Call.create({"phone_number": "99177", "user_id": self.dev.id,
                           "type_call": "outgoing"})
        self.assertEqual(old.format_call()["phoneNumber"], "177")
        self.assertEqual(Call.with_user(self.dev).pbx_redial_number()["number"], "177")
