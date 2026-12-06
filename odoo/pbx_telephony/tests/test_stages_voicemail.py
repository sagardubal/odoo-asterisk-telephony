# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""primary / secondary device ringing (user and team calls) and
voicemail messages as call recordings."""

from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, new_test_user, tagged

from .common import PbxTelephonyCase, configure_india, public_recordings

B = "Local/{}@ring-device/n"
A = "Local/{}@from-internal/n"


@tagged("post_install", "-at_install", "pbx_telephony")
class TestPrimaryDevice(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Device = cls.env["pbx.telephony.device"]
        # Alice (Sales): desk 139, browser 99136, analog 339
        cls.alice = cls._make_user("p_alice", "139", cls.team_sales)
        cls.alice.voip_username = "99136"
        cls.alice.action_pbx_create_standard_devices()
        cls.n_browser = cls.alice.pbx_device_ids.filtered(lambda d: d.kind == "browser")
        # Hank (Sales): browser 119 only, no primary
        cls.hank = new_test_user(cls.env, "p_harnish", groups="base.group_user")
        cls.env["crm.team.member"].create(
            {"crm_team_id": cls.team_sales.id, "user_id": cls.hank.id}
        )
        Device.create({"user_id": cls.hank.id, "kind": "browser", "extension": "119"})
        # sales_user (ext 201) is a Sales member without devices
        cls.did_sales = cls.env["pbx.telephony.did"].create(
            {"number": "+919876520001", "name": "Sales line", "mode": "shared",
             "team_id": cls.team_sales.id}
        )

    def _route(self, stages=2, did=""):
        self._touch(self.alice, days_ago=1)
        return self.Router.resolve(self.phone, did, stages)

    # -- user calls ----------------------------------------------------
    def test_no_primary_all_at_once(self):
        res = self._route()
        self.assertEqual(res["ring_targets"], "&".join([B.format(139), B.format(99136),
                                                        A.format(339)]))
        self.assertEqual((res["ring_targets2"], res["ring_seconds1"], res["ring_seconds2"]),
                         ("", 20, 0))

    def test_primary_then_secondary(self):
        self.alice.pbx_primary_device_id = self.n_browser
        res = self._route()
        self.assertEqual(res["target_type"], "user")
        self.assertEqual(res["ring_targets"], B.format(99136))
        self.assertEqual(res["ring_targets2"], B.format(139) + "&" + A.format(339))
        self.assertEqual((res["ring_seconds1"], res["ring_seconds2"]), (10, 10))
        self.assertEqual(res["ring_seconds"], 20)  # old key: owner ring time
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.ring_seconds", "30")
        res = self._route()
        self.assertEqual((res["ring_seconds1"], res["ring_seconds2"]), (10, 20))
        # less than 10 s left for the secondary devices -> 15 s
        icp.set_param("pbx_telephony.ring_seconds", "15")
        res = self._route()
        self.assertEqual((res["ring_seconds1"], res["ring_seconds2"]), (10, 15))
        icp.set_param("pbx_telephony.primary_ring_seconds", "6")
        icp.set_param("pbx_telephony.ring_seconds", "20")
        res = self._route()
        self.assertEqual((res["ring_seconds1"], res["ring_seconds2"]), (6, 14))

    def test_old_connector_gets_old_answer(self):
        self.alice.pbx_primary_device_id = self.n_browser
        res = self._route(stages=1)
        self.assertNotIn("ring_targets2", res)
        self.assertNotIn("ring_seconds1", res)
        self.assertEqual(sorted(res["ring_targets"].split("&")),
                         sorted([B.format(139), B.format(99136), A.format(339)]))

    def test_primary_not_ringing_or_alone(self):
        self.alice.pbx_primary_device_id = self.n_browser
        self.n_browser.ring_inbound = False  # primary switched off: all others at once
        res = self._route()
        self.assertEqual(res["ring_targets"], B.format(139) + "&" + A.format(339))
        self.assertEqual(res["ring_targets2"], "")
        # the primary is the only ringing device: one stage, full ring time
        self.n_browser.ring_inbound = True
        (self.alice.pbx_device_ids - self.n_browser).write({"ring_inbound": False})
        res = self._route()
        self.assertEqual((res["ring_targets"], res["ring_targets2"], res["ring_seconds1"]),
                         (B.format(99136), "", 20))

    def test_primary_must_be_own_device(self):
        other = self.hank.pbx_device_ids
        with self.assertRaises(ValidationError):
            self.alice.pbx_primary_device_id = other

    def test_device_removed_clears_primary(self):
        self.alice.pbx_primary_device_id = self.n_browser
        self.n_browser.unlink()
        self.assertFalse(self.alice.pbx_primary_device_id)

    # -- team calls ----------------------------------------------------
    def test_team_call_staged(self):
        self.alice.pbx_primary_device_id = self.n_browser
        res = self.Router.resolve("9000000001", self.did_sales.number, 2)
        self.assertEqual((res["target_type"], res["extension"], res["reason"]),
                         ("team", "400", "did_shared"))
        self.assertEqual(res["team_id"], self.team_sales.id)
        # stage 1: Alice's primary + all of Hank's (no primary); sales_user
        # has no devices and is skipped
        self.assertEqual(sorted(res["ring_targets"].split("&")),
                         sorted([B.format(99136), B.format(119)]))
        self.assertEqual(res["ring_targets2"], B.format(139) + "&" + A.format(339))
        self.assertEqual((res["ring_seconds1"], res["ring_seconds2"]), (10, 10))

    def test_team_without_primaries_one_stage(self):
        res = self.Router.resolve("9000000001", self.did_sales.number, 2)
        self.assertEqual(len(res["ring_targets"].split("&")), 4)
        self.assertEqual((res["ring_targets2"], res["ring_seconds1"]), ("", 20))

    def test_team_inactive_member_skipped(self):
        self.hank.active = False
        res = self.Router.resolve("9000000001", self.did_sales.number, 2)
        self.assertNotIn("119", res["ring_targets"])

    def test_team_without_devices_uses_queue(self):
        # Tele Sales members (tele1, tele2) have no devices
        res = self.Router.resolve("9000000001", self.did_shared.number, 2)
        self.assertEqual((res["target_type"], res["extension"]), ("team", "410"))
        self.assertEqual(res["ring_targets"], "")
        self.assertNotIn("ring_targets2", res)

    def test_team_old_connector_uses_queue(self):
        res = self.Router.resolve("9000000001", self.did_sales.number, 1)
        self.assertEqual((res["target_type"], res["extension"], res["ring_targets"]),
                         ("team", "400", ""))
        self.assertNotIn("ring_targets2", res)

    def test_default_queue_not_staged(self):
        res = self.Router.resolve("9000000001", "+911111111111", 2)
        self.assertEqual((res["reason"], res["extension"], res["ring_targets"]),
                         ("default", "499", ""))

    def test_resolve_safe_passes_stages(self):
        self.alice.pbx_primary_device_id = self.n_browser
        self._touch(self.alice, days_ago=1)
        res = self.Router.resolve_safe(self.phone, "", 2)
        self.assertEqual(res["ring_targets"], B.format(99136))


@tagged("post_install", "-at_install", "pbx_telephony")
class TestVoicemailCalls(PbxTelephonyCase):
    def _event(self, **kw):
        payload = {
            "uniqueid": kw.pop("uniqueid", "VM-1"),
            "direction": "inbound",
            "caller": "+919000012345",
            "did": self.did_dedicated.number,
            "answered": 0,
            "disposition": "voicemail",
            "duration": 0,
            "start": "2026-09-29 05:30:00",
            "recording": "voicemail/default/490/1790662627-00000000",
        }
        payload.update(kw)
        res = self.Router.record_call_event(payload)
        return self.env["voip.call"].browse(res["call_id"]), res

    def test_voicemail_message_is_the_recording(self):
        public_recordings(self.env, self.sales_user)
        call, res = self._event()
        self.assertEqual(call.pbx_disposition, "voicemail")
        self.assertTrue(call.pbx_has_voicemail)
        self.assertTrue(call.pbx_has_recording)
        self.assertEqual(call.sudo().pbx_recording_file,
                         "voicemail/default/490/1790662627-00000000")
        self.assertEqual(call.pbx_is_missed, 1)
        # call-back task for the dedicated DID's owner, saying it is a voicemail
        activity = self.env["mail.activity"].browse(res["activity_id"])
        self.assertEqual(activity.user_id, self.sales_user)
        self.assertIn("Voicemail from", activity.note)
        self.assertIn(f"/pbx_telephony/recording/{call.id}", activity.note)
        # a second message from the same customer is noted on the same task
        call2, res2 = self._event(uniqueid="VM-2")
        self.assertEqual(res2["activity_id"], activity.id)
        self.assertEqual(activity.note.count("Voicemail from"), 2)

    def test_owner_leg_recording_is_not_a_voicemail(self):
        call, __ = self._event(recording="2026/09/29/in-1.wav")
        self.assertEqual(call.pbx_disposition, "voicemail")
        self.assertFalse(call.pbx_has_voicemail)
        self.assertTrue(call.pbx_has_recording)
        call2, __ = self._event(uniqueid="VM-3", recording="")
        self.assertFalse(call2.pbx_has_voicemail or call2.pbx_has_recording)
        call3, __ = self._event(uniqueid="VM-4", disposition="no_answer")
        self.assertFalse(call3.pbx_has_voicemail)  # only a voicemail call


@tagged("post_install", "-at_install", "pbx_telephony")
class TestStagesEndpoint(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        configure_india(cls.env)
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.route_token", "s3cret-token")
        icp.set_param("pbx_telephony.allowed_ips", "")
        icp.set_param("pbx_telephony.ring_seconds", "20")
        icp.set_param("pbx_telephony.primary_ring_seconds", "10")
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "rec-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        cls.env["pbx.telephony.device"].with_context(active_test=False).search(
            [("extension", "in", ["7119", "7120"])]
        ).unlink()
        cls.team = cls.env["crm.team"].create(
            {"name": "Sales line", "pbx_team_kind": "sales", "pbx_queue_extension": "401"}
        )
        cls.agent = new_test_user(cls.env, "stg_agent", groups="base.group_user")
        cls.env["crm.team.member"].create({"crm_team_id": cls.team.id, "user_id": cls.agent.id})
        Device = cls.env["pbx.telephony.device"]
        cls.primary = Device.create(
            {"user_id": cls.agent.id, "kind": "browser", "extension": "7119"}
        )
        Device.create({"user_id": cls.agent.id, "kind": "desk", "extension": "7120"})
        cls.agent.pbx_primary_device_id = cls.primary
        cls.env["pbx.telephony.did"].create(
            {"number": "+919876520002", "mode": "shared", "team_id": cls.team.id}
        )
        public_recordings(cls.env, cls.agent)
        cls.call = cls.env["voip.call"].create({
            "phone_number": "+919000012345", "user_id": cls.agent.id,
            "pbx_disposition": "voicemail", "pbx_has_recording": True,
            "pbx_has_voicemail": True,
            "pbx_recording_file": "voicemail/default/490/1790662627-00000000",
        })

    def _get(self, **params):
        return self.url_open("/pbx_telephony/route?" + "&".join(
            f"{k}={v}" for k, v in params.items()), headers={"X-PBX-Token": "s3cret-token"})

    def test_stages_param(self):
        data = self._get(did="9876520002", caller="9000099999", stages=2).json()
        self.assertEqual(data["target_type"], "team")
        self.assertEqual(data["ring_targets"], "Local/7119@ring-device/n")
        self.assertEqual(data["ring_targets2"], "Local/7120@ring-device/n")
        self.assertEqual((data["ring_seconds1"], data["ring_seconds2"]), (10, 10))
        # an old connector (no stages) gets exactly the old answer
        data = self._get(did="9876520002", caller="9000099999").json()
        self.assertEqual((data["extension"], data["ring_targets"]), ("401", ""))
        self.assertNotIn("ring_targets2", data)
        data = self._get(did="9876520002", caller="9000099999", stages="x").json()
        self.assertNotIn("ring_targets2", data)
        text = self._get(did="9876520002", caller="9000099999", stages=2, format="kv").text
        self.assertIn("ring_targets2=Local/7120@ring-device/n", text)

    def test_voicemail_streams_signed_path(self):
        self.authenticate("stg_agent", "stg_agent")
        resp = MagicMock(status_code=200, headers={"Content-Type": "audio/wav",
                                                   "Content-Length": "4"})
        resp.iter_content.return_value = iter([b"RIFF"])
        with patch("odoo.addons.pbx_telephony.controllers.main.requests.get",
                   return_value=resp) as get:
            res = self.url_open(f"/pbx_telephony/recording/{self.call.id}")
        self.assertEqual((res.status_code, res.content), (200, b"RIFF"))
        q = {k: v[0] for k, v in parse_qs(urlparse(get.call_args.args[0]).query).items()}
        self.assertEqual(q["file"], "voicemail/default/490/1790662627-00000000")
