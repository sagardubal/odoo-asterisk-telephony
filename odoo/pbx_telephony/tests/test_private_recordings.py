# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Private recordings:
on by default for every Phone User; only members of "Telephony: play
private recordings" can play them, not Telephony managers or admins."""

from unittest.mock import MagicMock, patch

from odoo.exceptions import UserError
from odoo.tests import HttpCase, new_test_user, tagged
from odoo.tools import mute_logger

from .common import PbxTelephonyCase

GROUP = "pbx_telephony.group_recording_private"
NUMBERS = ["117", "171", "172", "173", "991171"]


class PrivateCase(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Person = cls.env["pbx.telephony.person"].with_context(pbx_no_sync=True)
        cls.Call = cls.env["voip.call"]
        # a live copy may hold real Phone Users on these numbers
        cls.Person.with_context(active_test=False).search(
            ["|", "|", ("voip_number", "in", NUMBERS), ("odoo_number", "in", NUMBERS),
             ("analog_number", "in", NUMBERS)]).unlink()
        cls.group = cls.env.ref(GROUP)
        mk = lambda login, groups: new_test_user(cls.env, login, groups=groups)  # noqa: E731
        cls.agent = mk("pr_agent", "base.group_user,pbx_telephony.group_user")
        cls.agent2 = mk("pr_agent2", "base.group_user,pbx_telephony.group_user")
        cls.boss = mk("pr_boss", "base.group_user,pbx_telephony.group_manager,base.group_system")
        # the owner: a Telephony manager AND a member (the group gives no read access
        # to calls; record rules still apply)
        cls.listener = mk("pr_listener", "base.group_user,pbx_telephony.group_manager," + GROUP)
        # new Phone Users are NOT private by default; these are
        cls.p_agent = cls.Person.create({"user_id": cls.agent.id, "voip_number": "171",
                                         "private_recordings": True})
        cls.p_agent2 = cls.Person.create({"user_id": cls.agent2.id, "voip_number": "172",
                                          "private_recordings": True})
        cls.p_desk = cls.Person.create({"name": "Desk Person", "voip_number": "117",
                                        "private_recordings": True})

    def _call(self, **vals):
        vals = dict({"phone_number": "+919000012345", "pbx_has_recording": True,
                     "pbx_recording_file": "2026/10/03/in-1.wav"}, **vals)
        return self.Call.create(vals)


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPrivateRecordings(PrivateCase):
    def test_default_off_for_new_persons(self):
        # owner decision: only he and Ivan are private; new people are not
        person = self.Person.create({"name": "New Hire", "voip_number": "173"})
        self.assertFalse(person.private_recordings)
        self.assertFalse(self.env["pbx.telephony.person"].default_get(
            ["private_recordings"])["private_recordings"])

    def test_group_not_implied_by_manager_or_admin(self):
        for xmlid in ("pbx_telephony.group_manager", "base.group_system",
                      "base.group_erp_manager"):
            self.assertNotIn(self.group, self.env.ref(xmlid).trans_implied_ids, xmlid)
        self.assertFalse(self.boss.has_group(GROUP))
        self.assertNotIn(self.env.ref("base.user_admin"), self.group.users)
        self.assertTrue(self.listener.has_group(GROUP))

    def test_call_privacy(self):
        own = self._call(user_id=self.agent.id)
        unknown = self._call(user_id=False)
        nobody_known = self._call(user_id=self.manager.id)  # a user without Phone User
        self.assertTrue(own.pbx_recording_private)
        self.assertTrue(unknown.pbx_recording_private, "no identifiable person = private")
        self.assertTrue(nobody_known.pbx_recording_private)
        # agent switches off: their own calls become playable for normal access
        self.p_agent.private_recordings = False
        self.assertFalse(own.pbx_recording_private)
        self.assertTrue(unknown.pbx_recording_private)
        self.assertTrue(own.with_user(self.agent).pbx_can_play_recording)
        self.assertTrue(own.with_user(self.boss).pbx_can_play_recording)
        # an internal call with a private colleague (172) stays private
        internal = self._call(user_id=self.agent.id, pbx_direction="internal",
                              phone_number="171", pbx_callee="172")
        self.assertTrue(internal.pbx_recording_private)
        self.p_agent2.private_recordings = False
        self.assertFalse(internal.pbx_recording_private)
        # a party seen only by its extension (shared desk 117, rang)
        desk = self._call(user_id=self.agent.id, pbx_party_numbers="117 171")
        self.assertTrue(desk.pbx_recording_private)
        self.p_desk.private_recordings = False
        self.assertFalse(desk.pbx_recording_private)
        # on again: private again; the change is in the Change Log
        self.p_agent.private_recordings = True
        self.assertTrue(own.pbx_recording_private)
        log = self.env["pbx.telephony.audit"].search(
            [("field_name", "=", "private_recordings"), ("target_user_id", "=", self.agent.id)])
        self.assertEqual(log.mapped("new_value"), ["on", "off"])
        # reassigning a call recomputes it
        own.user_id = self.agent2
        self.assertFalse(own.pbx_recording_private)

    def test_can_play_and_play_action(self):
        call = self._call(user_id=self.agent.id)
        self.assertFalse(call.with_user(self.agent).pbx_can_play_recording)
        self.assertFalse(call.with_user(self.boss).pbx_can_play_recording)
        self.assertTrue(call.with_user(self.listener).pbx_can_play_recording)
        with self.assertRaises(UserError):
            call.with_user(self.boss).action_pbx_play_recording()
        self.assertEqual(call.with_user(self.listener).sudo(False).action_pbx_play_recording()["url"],
                         f"/pbx_telephony/recording/{call.id}")
        # the file path: group members only (not admins)
        self.assertNotIn("pbx_recording_file", self.Call.with_user(self.boss).fields_get())
        self.assertIn("pbx_recording_file", self.Call.with_user(self.listener).fields_get())

    def test_links_hidden_for_private(self):
        Router = self.env["pbx.telephony.router"]
        partner = self.env["res.partner"].create({"name": "Private Customer",
                                                  "phone": "+919000077777"})
        res = Router.record_call_event({
            "uniqueid": "PR-VM-1", "direction": "inbound", "caller": "+919000077777",
            "disposition": "voicemail", "owner_user_id": self.agent.id,
            "recording": "voicemail/default/171/1-0", "rang": ["171"],
        })
        call = self.Call.browse(res["call_id"])
        self.assertEqual(call.pbx_party_numbers, "171")
        self.assertTrue(call.pbx_recording_private)
        activity = self.env["mail.activity"].browse(res["activity_id"])
        self.assertNotIn("/pbx_telephony/recording/", str(activity.note))
        bodies = " ".join(str(b) for b in partner.message_ids.mapped("body"))
        self.assertIn("+919000077777", bodies)
        self.assertNotIn("/pbx_telephony/recording/", bodies)
        # switched off: the link is back on the next call
        self.p_agent.private_recordings = False
        res = Router.record_call_event({
            "uniqueid": "PR-VM-2", "direction": "inbound", "caller": "+919000077777",
            "disposition": "voicemail", "owner_user_id": self.agent.id,
            "recording": "voicemail/default/171/2-0", "rang": ["171"],
        })
        call2 = self.Call.browse(res["call_id"])
        self.assertFalse(call2.pbx_recording_private)
        self.assertIn(f"/pbx_telephony/recording/{call2.id}",
                      str(self.env["mail.activity"].browse(res["activity_id"]).note))

    def test_recompute_all_in_batches(self):
        calls = self._call(user_id=self.agent.id) | self._call(user_id=self.agent2.id) \
            | self._call(user_id=False)
        self.env.cr.execute("UPDATE voip_call SET pbx_recording_private = NULL WHERE id = ANY(%s)",
                            (calls.ids,))
        self.p_agent2.with_context(pbx_no_sync=True).private_recordings = False
        self.Call._pbx_recompute_recording_private(all_calls=True, batch=2)
        self.env.invalidate_all()
        self.assertEqual(calls.mapped("pbx_recording_private"), [True, False, True])


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPrivateRecordingRoutes(HttpCase, PrivateCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "rec-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        cls.call = cls._call(cls, user_id=cls.agent.id)

    def _get(self, login):
        self.authenticate(login, login)
        upstream = MagicMock(status_code=200, headers={"Content-Type": "audio/wav",
                                                       "Content-Length": "4"})
        upstream.iter_content.return_value = iter([b"RIFF"])
        with patch("odoo.addons.pbx_telephony.controllers.main.requests.get",
                   return_value=upstream) as get, mute_logger("odoo.http"):
            res = self.url_open(f"/pbx_telephony/recording/{self.call.id}")
        return res, get

    def test_proxy(self):
        self.assertTrue(self.call.pbx_recording_private)
        for login in ("pr_boss", "pr_agent"):
            res, get = self._get(login)
            self.assertEqual(res.status_code, 403, login)
            self.assertNotIn("private", res.text.lower())
            get.assert_not_called()
        res, get = self._get("pr_listener")
        self.assertEqual((res.status_code, res.content), (200, b"RIFF"))
        # switched off: normal access rules (own call, manager)
        self.p_agent.private_recordings = False
        for login in ("pr_agent", "pr_boss"):
            self.assertEqual(self._get(login)[0].status_code, 200, login)
        self.assertEqual(self._get("pr_agent2")[0].status_code, 404)  # not their call
