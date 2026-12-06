# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""calls and another company's contacts; Telephony per company.

Live (Nov 2026): Two users' Odoo went blank - a click-to-call had
linked their call to a contact of another company, and reading its name in
the softphone history raised AccessError."""
from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestCompanyScope(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pbx = cls.env.ref("base.main_company")
        cls.pbx.pbx_telephony_enabled = True
        cls.other = cls.env["res.company"].create({"name": "Other Co (scope test)"})
        cls.other_contact = cls.env["res.partner"].create({
            "name": "Other Co Customer", "mobile": "+919991177001",
            "company_id": cls.other.id, "is_company": True})
        cls.agent = cls._make_user("t_scope_agent", "150", cls.team_tele)
        cls.agent.write({"company_id": cls.pbx.id, "company_ids": [(6, 0, [cls.pbx.id])]})

    def _call(self, user, partner):
        return self.env["voip.call"].create({
            "user_id": user.id, "partner_id": partner.id, "phone_number": partner.mobile,
            "type_call": "outgoing", "state": "aborted",
            "pbx_direction": "outbound", "pbx_source": "click_to_call"})

    def _env(self, user, *companies):
        return self.env(user=user.id, context=dict(
            self.env.context, allowed_company_ids=[c.id for c in companies]))

    # ------------------------------------------------------------------
    # Fix 1: a call with another company's contact
    # ------------------------------------------------------------------
    def test_other_company_contact_does_not_break_history(self):
        call = self._call(self.agent, self.other_contact)
        Call = self.env["voip.call"].with_user(self.agent)
        # the softphone's history at page load (this raised AccessError)
        row = next(r for r in Call.get_recent_calls("", 0, 20) if r["id"] == call.id)
        self.assertFalse(row["partner"])
        self.assertNotIn("Other Co Customer", row["pbxName"])
        self.assertNotIn("Other Co Customer", row["displayName"])
        self.assertNotIn("Other Co Customer", Call.browse(call.id).display_name)
        self.assertEqual(Call.pbx_redial_number()["name"], "")
        mp = self.env["pbx.telephony.my.phone"].with_user(self.agent).get_calls()
        mp_row = next(r for r in mp["calls"] if r["id"] == call.id)
        self.assertFalse(mp_row["partner_id"])
        self.assertNotIn("Other Co Customer", mp_row["name"])

    def test_readable_contact_still_shown(self):
        call = self._call(self.agent, self.customer)
        row = next(r for r in self.env["voip.call"].with_user(self.agent).get_recent_calls("", 0, 20)
                   if r["id"] == call.id)
        self.assertEqual(row["partner"]["id"], self.customer.id)
        self.assertEqual(row["pbxName"], self.customer.display_name)
        # an admin who has the other company selected sees the name
        admin = self.env.ref("base.user_admin")
        admin.company_ids |= self.other
        other_call = self._call(self.agent, self.other_contact)
        self.assertIn("Other Co Customer",
                      self._env(admin, self.pbx, self.other)["voip.call"].browse(other_call.id).display_name)

    # ------------------------------------------------------------------
    # Fix 2: only a contact of the caller's companies is linked
    # ------------------------------------------------------------------
    def test_contact_match_limited_to_companies(self):
        Partner = self.env["res.partner"]
        self.assertEqual(Partner._pbx_find_by_phone("9991177001"), self.other_contact)
        self.assertFalse(Partner._pbx_find_by_phone("9991177001", companies=self.pbx))
        own = Partner.create({"name": "Example Customer", "mobile": "99911 77001",
                              "company_id": self.pbx.id})
        # the own company's contact wins over the other company's company record
        self.assertEqual(Partner._pbx_find_by_phone("9991177001", companies=self.pbx), own)
        own.company_id = False
        self.assertEqual(Partner._pbx_find_by_phone("9991177001", companies=self.pbx), own)

    def test_click_to_call_links_no_other_company_contact(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        device = self.env["pbx.telephony.device"].create(
            {"user_id": self.agent.id, "kind": "analog", "extension": "339"})
        self.agent.write({"pbx_call_using": "desk", "pbx_c2c_device_id": device.id})
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"accepted": True}
        with patch("requests.post", return_value=resp):
            res = self.env["res.users"].with_user(self.agent).pbx_click_to_call("99911 77001")
        self.assertTrue(res["ok"], res)
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertFalse(call.partner_id)
        self.assertEqual(call.phone_number, "+919991177001")

    def test_pbx_event_links_no_other_company_contact(self):
        res = self.Router.record_call_event({
            "event": "answered", "direction": "inbound", "caller": "9991177001",
            "did": self.did_shared.number, "extension": "150", "duration": "45",
            "uniqueid": "scope.1"})
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.user_id, self.agent)
        self.assertFalse(call.partner_id)
        # an own-company customer is still linked
        res = self.Router.record_call_event({
            "event": "answered", "direction": "inbound", "caller": "9000012345",
            "did": self.did_shared.number, "extension": "150", "duration": "45",
            "uniqueid": "scope.2"})
        self.assertEqual(self.env["voip.call"].browse(res["call_id"]).partner_id, self.customer)

    # ------------------------------------------------------------------
    # Telephony only for the companies that have it switched on
    # ------------------------------------------------------------------
    def test_telephony_off_when_only_other_company_selected(self):
        self.agent.company_ids |= self.other
        on = self._env(self.agent, self.pbx, self.other)
        off = self._env(self.agent, self.other)
        self.assertTrue(on["res.company"]._pbx_telephony_on())
        self.assertFalse(off["res.company"]._pbx_telephony_on())
        self._call(self.agent, self.customer)
        self.assertTrue(on["voip.call"].get_recent_calls("", 0, 20))
        self.assertEqual(off["voip.call"].get_recent_calls("", 0, 20), [])
        self.assertEqual(off["voip.call"].pbx_missed_count(), 0)
        self.assertEqual(off["voip.call"].pbx_redial_number(), {"number": "", "name": ""})
        with self.assertRaises(UserError):
            off["voip.call"].create_call({"phone_number": "+919991177001"})
        with patch("requests.post") as post:
            res = off["res.users"].pbx_click_to_call("99900 12345")
        self.assertFalse(res["ok"])
        post.assert_not_called()
        info = off.user._voip_get_info()
        self.assertEqual((info["mode"], info["pbx_id"], info["pbx_password"]), ("off", False, False))
        self.assertTrue(info["pbx_disabled"])
        self.assertNotIn("pbx_disabled", on.user._voip_get_info())

    def test_telephony_menus_hidden_outside_enabled_companies(self):
        app = self.env.ref("pbx_telephony.menu_pbx_telephony_app")
        self.manager.company_ids |= self.other
        on = self._env(self.manager, self.pbx)
        off = self._env(self.manager, self.other)
        self.assertIn(app.id, on["ir.ui.menu"].load_menus(False)["root"]["children"])
        menus = off["ir.ui.menu"].load_menus(False)
        self.assertNotIn(app.id, menus["root"]["children"])
        self.assertFalse([m for k, m in menus.items() if k != "root" and m.get("appID") == app.id])
        # Odoo's per-user menu cache is not changed by the filtering
        self.assertIn(app.id, on["ir.ui.menu"].load_menus(False))

    def test_user_of_other_company_only(self):
        outsider = new_test_user(self.env, "t_scope_out", groups="base.group_user",
                                 company_id=self.other.id, company_ids=[(6, 0, [self.other.id])])
        with patch("requests.post") as post:
            res = outsider.sudo()._pbx_c2c_start("99900 12345")  # the Call API path
        self.assertEqual(res["error"], "telephony_disabled")
        post.assert_not_called()
        self.assertEqual(self.env(user=outsider.id).user._voip_get_info()["mode"], "off")

    def test_enable_default(self):
        Company = self.env["res.company"]
        Company.search([]).pbx_telephony_enabled = False
        enabled = Company._pbx_telephony_enable_default()
        self.assertTrue(enabled)
        self.assertNotIn(self.other, enabled)
        self.assertTrue(all(enabled.mapped("pbx_telephony_enabled")))
        # never overrides a choice already made
        self.assertFalse(Company._pbx_telephony_enable_default())
