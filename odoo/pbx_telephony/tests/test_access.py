# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from odoo.exceptions import AccessError, ValidationError

from .common import PbxTelephonyCase


class TestCallVisibility(PbxTelephonyCase):
    def _call(self, user=False, team=False, number="+919990000001"):
        return self.env["voip.call"].create({
            "phone_number": number, "type_call": "incoming", "state": "missed",
            "user_id": user and user.id, "pbx_team_id": team and team.id,
            "pbx_direction": "inbound",
        })

    def test_agent_sees_own_and_team_unanswered_calls(self):
        own = self._call(self.tele_user)
        team_unanswered = self._call(team=self.team_tele)
        colleague = self._call(self.tele_user2)
        other_team = self._call(team=self.team_sales)
        visible = self.env["voip.call"].with_user(self.tele_user).search(
            [("id", "in", (own | team_unanswered | colleague | other_team).ids)])
        self.assertEqual(visible, own | team_unanswered)

    def test_manager_sees_all(self):
        calls = self._call(self.tele_user) | self._call(team=self.team_sales)
        manager = self._make_user("tmgr", "250", self.team_sales)
        manager.groups_id = [(4, self.env.ref("pbx_telephony.group_manager").id)]
        self.assertTrue(manager.has_group("pbx_telephony.group_user"))
        self.assertEqual(
            self.env["voip.call"].with_user(manager).search([("id", "in", calls.ids)]), calls)

    def test_users_and_phones_action_loads(self):
        action = self.env.ref("pbx_telephony.action_users_pbx_phones")
        view = self.env.ref("pbx_telephony.view_users_pbx_phones_list")
        self.env["res.users"].get_views([(view.id, "list")])
        self.assertEqual(action.res_model, "res.users")


class TestColleagueDirectory(PbxTelephonyCase):
    def test_phone_search_lists_colleagues_by_name_and_extension(self):
        self.tele_user.name = "Alice Test"
        Partner = self.env["res.partner"].with_user(self.sales_user)
        by_name = Partner.voip_get_contacts("Alice", 0, 13)
        self.assertEqual(by_name[0]["landlineNumber"], "301")
        self.assertIn("ext 301", by_name[0]["displayName"])
        self.assertFalse(by_name[0]["mobileNumber"])  # never a colleague's mobile
        by_ext = Partner.voip_get_contacts("30", 0, 13)
        self.assertTrue({"301", "302"} <= {c["landlineNumber"] for c in by_ext})
        # no colleagues on the unfiltered first page or on later pages
        self.assertFalse(any("ext " in c["displayName"] for c in Partner.voip_get_contacts("", 0, 13)))
        self.assertFalse(any("ext " in c["displayName"] for c in Partner.voip_get_contacts("Alice", 13, 13)))


class TestVoipUsernameHardening(PbxTelephonyCase):
    """voip_username becomes a dialplan extension: digits only, admin-only."""

    def test_username_must_be_digits(self):
        for bad in ("1;System(rm)", "12@x", "1", "123456789", "ab"):
            with self.assertRaises(ValidationError, msg=bad):
                self.tele_user.voip_username = bad
        self.tele_user.voip_username = "991999"
        self.tele_user.voip_username = False

    def test_not_self_writeable(self):
        fields_ = self.env["res.users"].SELF_WRITEABLE_FIELDS
        for name in ("voip_username", "voip_password", "voip_pbx_id"):
            self.assertNotIn(name, fields_)


class TestCallUnlinkRights(PbxTelephonyCase):
    def test_only_managers_delete_calls(self):
        call = self.env["voip.call"].create({
            "phone_number": "+919990000002", "type_call": "incoming", "state": "missed",
            "user_id": self.tele_user.id, "pbx_direction": "inbound"})
        with self.assertRaises(AccessError):
            call.with_user(self.tele_user).unlink()
        manager = self._make_user("tmgr2", "251", self.team_sales)
        manager.groups_id = [(4, self.env.ref("pbx_telephony.group_manager").id)]
        call.with_user(manager).unlink()
        self.assertFalse(call.exists())
