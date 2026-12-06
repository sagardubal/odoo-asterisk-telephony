# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from odoo import fields
from odoo.tests import new_test_user, tagged

from .common import PbxTelephonyCase


@tagged("post_install", "-at_install", "pbx_telephony")
class TestDevices(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Device = cls.env["pbx.telephony.device"]
        # Alice: desk 139, analog 339, browser login still 99136 (old desk 136)
        cls.alice = cls._make_user("t_nidhi", "139", cls.team_tele)
        cls.alice.voip_username = "99136"
        cls.alice.action_pbx_create_standard_devices()
        # Kim used to have desk 136: an old number that must not win
        cls.kim = cls._make_user("t_bansi", "136", cls.team_tele)
        # Hank: browser-only extension 119, no desk
        cls.hank = new_test_user(cls.env, "t_harnish", groups="base.group_user")
        cls.env["crm.team.member"].create({"crm_team_id": cls.team_sales.id, "user_id": cls.hank.id})
        cls.Device.create({"user_id": cls.hank.id, "kind": "browser", "extension": "119"})

    def test_standard_devices(self):
        self.assertEqual(
            sorted((d.kind, d.extension) for d in self.alice.pbx_device_ids),
            [("analog", "339"), ("browser", "99136"), ("desk", "139")],
        )

    def test_ring_targets(self):
        self._touch(self.alice, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["owner_user_id"], self.alice.id)
        self.assertEqual(
            res["ring_targets"],
            "Local/139@ring-device/n&Local/99136@ring-device/n"
            "&Local/339@from-internal/n",
        )
        # "ring on" is per device
        self.alice.pbx_device_ids.filtered(lambda d: d.kind == "browser").ring_inbound = False
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertNotIn("99136", res["ring_targets"])
        # templates are settings; a device can override
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.dial_pjsip", "PJSIP/{ext}")
        self.alice.pbx_device_ids.filtered(lambda d: d.kind == "analog").dial_override = "Local/339@matrix-out/n"
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["ring_targets"], "PJSIP/139&Local/339@matrix-out/n")
        with self.assertRaises(Exception), self.cr.savepoint():
            self.alice.pbx_device_ids[:1].dial_override = "PJSIP/1,,,30)"

    def test_browser_only_user_is_routable(self):
        self.assertFalse(self.hank.pbx_extension)
        self._touch(self.hank, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["owner_user_id"], self.hank.id)
        self.assertEqual(res["ring_targets"], "Local/119@ring-device/n")

    def test_no_devices_keeps_follow_me(self):
        self._touch(self.tele_user, days_ago=1)
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual((res["extension"], res["ring_targets"]), ("301", ""))

    def test_cdr_attribution_by_device(self):
        Users = self.env["res.users"]
        self.assertEqual(Users._pbx_find_by_extension("99136"), self.alice)
        self.assertEqual(Users._pbx_find_by_extension("339"), self.alice)
        self.assertEqual(Users._pbx_find_by_extension("136"), self.kim)
        # browser 99136 answered; the connector maps it to "136" but sends the raw endpoint
        res = self.Router.record_call_event({
            "uniqueid": "d1", "direction": "inbound", "caller": "9000012345",
            "extension": "136", "endpoint": "99136", "answered": 1, "duration": 40,
        })
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.user_id, self.alice)
        self.assertEqual(call.pbx_team_id, self.team_tele)
        self.assertEqual(self.Affinity.browse(res["affinity_id"]).user_id, self.alice)
        # outbound from the analog desk (339 via Matrix, mapped to 139)
        res = self.Router.record_call_event({
            "uniqueid": "d2", "direction": "outbound", "caller": "919000012345",
            "extension": "139", "endpoint": "339", "answered": 1, "duration": 25,
            "trunk": "Plivo",
        })
        self.assertEqual(self.env["voip.call"].browse(res["call_id"]).user_id, self.alice)
        self.assertEqual(self.Affinity.browse(res["affinity_id"]).last_direction, "outbound")

    def test_missed_on_analog_counts_for_that_user(self):
        res = self.Router.record_call_event({
            "uniqueid": "d3", "direction": "inbound", "caller": "9111111111",
            "answered": 0, "disposition": "no_answer", "rang": ["339"],
            "did": "+911111111111",
        })
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.user_id, self.alice)
        self.assertEqual(call.pbx_is_missed, 1)
        self.assertEqual(self.env["mail.activity"].browse(res["activity_id"]).user_id, self.alice)
        # a queue ringing several people does not pick one of them
        res = self.Router.record_call_event({
            "uniqueid": "d4", "direction": "inbound", "caller": "9111111112",
            "answered": 0, "rang": ["339", "301"], "did": "+911111111111",
        })
        self.assertNotEqual(self.env["voip.call"].browse(res["call_id"]).user_id, self.alice)

    def test_outbound_cid_by_endpoint(self):
        self.did_shared.pool_user_ids = [(4, self.alice.id)]
        self.alice.pbx_default_did_id = self.did_shared
        res = self.Router.outbound_caller_id("136", endpoint="99136")
        self.assertEqual(res["user_id"], self.alice.id)
        self.assertEqual(res["caller_id"], self.did_shared.number)

    def test_outbound_cid_browser_only_user_by_desk_number(self):
        """19 Oct 2026: telecallers with only an Odoo phone (99211...) click-to-
        call as "211"; the PBX asked for 211 and got the route default."""
        heidi = new_test_user(self.env, "t_aniksha", groups="base.group_user")
        heidi.voip_username = "99217"
        self.did_shared.pool_user_ids = [(4, heidi.id)]
        heidi.pbx_default_did_id = self.did_shared
        res = self.Router.outbound_caller_id("217")
        self.assertEqual((res["user_id"], res["caller_id"]), (heidi.id, self.did_shared.number))
        # two users on the same desk number: no guessing
        other = new_test_user(self.env, "t_other217", groups="base.group_user")
        other.voip_username = "992171"
        self.assertEqual(self.Router.outbound_caller_id("217")["reason"], "unknown_ext")

    def test_sip_library_is_packaged(self):
        # production once lost static/lib/sip.js ("SIP is not defined")
        state = self.env["res.users"].with_user(self.alice).pbx_telephony_get_state()
        self.assertTrue(state["lib_ok"])


@tagged("post_install", "-at_install", "pbx_telephony")
class TestClickToCall(PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        cls.alice = cls._make_user("t_nidhi2", "139", cls.team_tele)
        cls.env["pbx.telephony.device"].create(
            [{"user_id": cls.alice.id, "kind": "analog", "extension": "339"},
             {"user_id": cls.alice.id, "kind": "browser", "extension": "99136"}]
        )
        cls.alice.pbx_call_using = "desk"
        cls.alice.pbx_c2c_device_id = cls.alice.pbx_device_ids.filtered(lambda d: d.kind == "analog")

    def _c2c(self, number="99900 12345", status=200, accepted=True):
        resp = MagicMock(status_code=status, content=b"x")
        resp.json.return_value = {"accepted": accepted}
        with patch("requests.post", return_value=resp) as post:
            res = self.env["res.users"].with_user(self.alice).pbx_click_to_call(number)
        return res, post

    def test_click_to_call_request(self):
        res, post = self._c2c()
        self.assertTrue(res["ok"], res)
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual((call.state, call.pbx_source, call.user_id), ("calling", "click_to_call", self.alice))
        args, kwargs = post.call_args
        self.assertEqual(args[0], "http://192.0.2.10:8765/c2c")
        self.assertEqual(kwargs["headers"]["X-PBX-Connector-Token"], "conn-token")
        self.assertEqual(kwargs["json"]["device"], "Local/339@from-internal/n")  # not the browser
        self.assertEqual(kwargs["json"]["desk_ext"], "139")
        self.assertEqual(kwargs["json"]["number"], "09990012345")
        self.assertEqual(kwargs["json"]["id"], call.id)

    def test_click_to_call_internal_extension(self):
        # desk-phone users dialling a colleague (browser 991171, desk 101, conference 800)
        for number in ("991171", "101", "800"):
            res, post = self._c2c(number)
            self.assertTrue(res["ok"], res)
            payload = post.call_args[1]["json"]
            self.assertEqual(payload["number"], number)  # no outside-line prefix
            call = self.env["voip.call"].browse(res["call_id"])
            self.assertEqual(call.phone_number, number)
            self.assertFalse(call.partner_id)

    def test_no_default_c2c_device(self):
        other = self._make_user("t_other", "150", self.team_tele)
        self.env["pbx.telephony.device"].create(
            {"user_id": other.id, "kind": "desk", "extension": "150"})
        other.pbx_call_using = "desk"
        resp = MagicMock(status_code=200, content=b"x")
        with patch("requests.post", return_value=resp) as post:
            res = self.env["res.users"].with_user(other).pbx_click_to_call("9990012345")
        self.assertFalse(res["ok"])
        self.assertIn("No click-to-call device", res["message"])
        post.assert_not_called()

    def test_click_to_call_errors(self):
        self.assertFalse(self._c2c("+0123456789")[0]["ok"])
        self.assertFalse(self._c2c("abc")[0]["ok"])
        res, _ = self._c2c(accepted=False)
        self.assertFalse(res["ok"])
        self.assertEqual(self.env["voip.call"].browse(res["call_id"]).state, "aborted")
        self.alice.pbx_device_ids.filtered(lambda d: d.kind == "analog").active = False
        res, post = self._c2c()
        self.assertFalse(res["ok"])
        post.assert_not_called()

    def test_progress_and_cdr_link(self):
        res, _ = self._c2c()
        call = self.env["voip.call"].browse(res["call_id"])
        Users = self.env["res.users"]
        with patch.object(type(Users), "_bus_send") as bus:
            Users._pbx_c2c_status({"id": call.id, "stage": "desk", "status": "answered"})
        self.assertEqual((call.state, call.pbx_c2c_status), ("calling", "desk:answered"))
        kind, message = bus.call_args.args
        self.assertEqual(kind, "simple_notification")
        self.assertIn("Desk answered", message["message"])
        Users._pbx_c2c_status({"id": call.id, "stage": "customer", "status": "ANSWER"})
        # the PBX record of that call links to the same row (no duplicate)
        before = self.env["voip.call"].search_count([])
        ev = self.Router.record_call_event({
            "uniqueid": "c2c-1", "direction": "outbound", "caller": "919990012345",
            "extension": "139", "endpoint": "339", "answered": 1, "duration": 65,
            "ring_seconds": 6, "trunk": "Plivo", "tags": f"C2C-{call.id}-139",
            "recording": "2026/09/26/out-1.wav",
        })
        self.assertEqual(ev["call_id"], call.id)
        self.assertEqual(self.env["voip.call"].search_count([]), before)
        self.assertEqual((call.state, call.pbx_line, call.pbx_direction), ("terminated", "plivo", "outbound"))
        self.assertTrue(call.pbx_has_recording)
        self.assertEqual(call.pbx_source, "click_to_call")
        aff = self.Affinity.browse(ev["affinity_id"])
        self.assertEqual((aff.user_id, aff.phone), (self.alice, "+919990012345"))

    def test_desk_no_answer(self):
        res, _ = self._c2c()
        call = self.env["voip.call"].browse(res["call_id"])
        Users = self.env["res.users"]
        with patch.object(type(Users), "_bus_send") as bus:
            Users._pbx_c2c_status({"id": call.id, "stage": "desk", "status": "no_answer"})
        self.assertEqual(call.state, "aborted")
        self.assertIn("did not answer", bus.call_args.args[1]["message"])
        self.assertEqual(bus.call_args.args[1]["type"], "warning")

    def _c2c_targets(self, targets, announce=None):
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"accepted": True}
        with patch("requests.post", return_value=resp) as post:
            res = self.alice._pbx_c2c_start("99900 12345", targets=targets, announce=announce)
        return res, post

    def test_targets_and_announcement(self):
        browser = self.alice.pbx_device_ids.filtered(lambda d: d.kind == "browser")
        res, post = self._c2c_targets(
            [browser, "+91 98765 20003"], "Web lead lead for red chilli powder.")
        self.assertTrue(res["ok"], res)
        payload = post.call_args[1]["json"]
        self.assertEqual(payload["targets"], [
            {"dial": "Local/99136@ring-device/n", "label": browser.name,
             "kind": "device", "timeout": 20},
            {"dial": "Local/09876520003@from-internal/n", "label": "Mobile +919876520003",
             "kind": "mobile", "timeout": 30},
        ])
        self.assertEqual(payload["device"], "Local/99136@ring-device/n")  # old connectors
        self.assertEqual(payload["announce"], "Web lead lead for red chilli powder.")
        self.assertEqual(payload["number"], "09990012345")
        self.assertIn(browser.name, res["message"])
        call = self.env["voip.call"].browse(res["call_id"])
        Users = self.env["res.users"]
        with patch.object(type(Users), "_bus_send") as bus:
            Users._pbx_c2c_status({"id": call.id, "stage": "desk", "status": "answered",
                                    "target": "Mobile +919876520003"})
        self.assertEqual(call.pbx_c2c_target, "Mobile +919876520003")
        self.assertIn("Mobile +919876520003 answered", bus.call_args.args[1]["message"])
        self.assertEqual(call.state, "calling")

    def test_targets_skip_unusable(self):
        analog = self.alice.pbx_device_ids.filtered(lambda d: d.kind == "analog")
        analog.active = False
        res, post = self._c2c_targets([analog, "+0123456789", "abc"])
        self.assertEqual(res["error"], "no_target")
        post.assert_not_called()
        res, post = self._c2c_targets([analog, "9876520003"])
        self.assertTrue(res["ok"], res)
        self.assertEqual([t["kind"] for t in post.call_args[1]["json"]["targets"]], ["mobile"])
        self.assertNotIn("announce", post.call_args[1]["json"])

    def test_did_for_buyer_leg(self):
        # any active line, not only the user's pool; the next-call DID stays
        self.alice.write({"pbx_did_pool_ids": [(4, self.did_shared.id)],
                          "pbx_outbound_did_id": self.did_shared.id})
        resp = MagicMock(status_code=200, content=b"x")
        resp.json.return_value = {"accepted": True}
        with patch("requests.post", return_value=resp) as post:
            res = self.alice._pbx_c2c_start("99900 12345", targets=["9876520003"], did=self.did_care)
        self.assertTrue(res["ok"], res)
        self.assertEqual(post.call_args[1]["json"]["did"], self.did_care.number)
        call = self.env["voip.call"].browse(res["call_id"])
        self.assertEqual(call.pbx_did_id, self.did_care)
        self.Router.record_call_event({
            "uniqueid": "c2c-did-1", "direction": "outbound", "caller": "919990012345",
            "extension": "139", "answered": 1, "duration": 20, "ring_seconds": 4,
            "trunk": "Plivo", "tags": f"C2C-{call.id}-139"})
        self.assertEqual(call.pbx_did_id, self.did_care)
        self.assertEqual(self.alice.pbx_outbound_did_id, self.did_shared)

    def test_bad_did(self):
        self.did_care.active = False
        with patch("requests.post") as post:
            res = self.alice._pbx_c2c_start("99900 12345", targets=["9876520003"], did=self.did_care)
        self.assertEqual(res["error"], "bad_did")
        post.assert_not_called()

    def test_no_targets_keeps_old_payload(self):
        res, post = self._c2c()
        self.assertTrue(res["ok"], res)
        self.assertNotIn("targets", post.call_args[1]["json"])
        self.assertNotIn("did", post.call_args[1]["json"])


@tagged("post_install", "-at_install", "pbx_telephony")
class TestBackfillAndOwner(PbxTelephonyCase):
    def test_backfill_links_softphone_row_and_skips_tasks(self):
        start = datetime(2026, 9, 25, 6, 0, 0)
        soft = self.env["voip.call"].with_user(self.tele_user).create(
            {"phone_number": "090000-12345", "type_call": "outgoing", "state": "terminated"}
        )
        self.env.cr.execute("UPDATE voip_call SET create_date=%s WHERE id=%s",
                            (start + timedelta(seconds=20), soft.id))
        soft.invalidate_recordset()
        res = self.Router.record_call_event({
            "uniqueid": "bf-1", "direction": "outbound", "caller": "919000012345",
            "extension": "301", "answered": 1, "duration": 30, "backfill": 1,
            "start": fields.Datetime.to_string(start), "recording": "2026/09/25/x.wav",
        })
        self.assertEqual(res["call_id"], soft.id)
        self.assertTrue(soft.pbx_has_recording)
        self.assertEqual(soft.pbx_pbx_uniqueid, "bf-1")
        # outside +-60 s: a separate row
        res = self.Router.record_call_event({
            "uniqueid": "bf-2", "direction": "outbound", "caller": "919000012345",
            "extension": "301", "answered": 1, "duration": 30, "backfill": 1,
            "start": fields.Datetime.to_string(start + timedelta(minutes=5)),
        })
        self.assertNotEqual(res["call_id"], soft.id)
        # old missed calls: no call-back tasks, no chatter spam
        res = self.Router.record_call_event({
            "uniqueid": "bf-3", "direction": "inbound", "caller": "9000012345",
            "answered": 0, "backfill": 1, "did": self.did_shared.number,
        })
        self.assertFalse(res["activity_id"])
        msgs = self.customer.message_ids.filtered(lambda m: "call" in (m.body or ""))
        self.assertFalse(msgs)
        # idempotent
        again = self.Router.record_call_event({"uniqueid": "bf-3", "direction": "inbound",
                                               "caller": "9000012345", "answered": 0})
        self.assertTrue(again["duplicate"])

    def test_set_owner_wizard(self):
        self._touch(self.sales_user, days_ago=2)   # Sales would win on priority
        self._touch(self.tele_user, days_ago=1)
        wiz = self.env["pbx.telephony.set_owner.wizard"].with_user(self.manager).with_context(
            active_model="res.partner", active_id=self.customer.id
        ).create({"user_id": self.tele_user2.id, "reason": "customer asked"})
        self.assertEqual(wiz.phones, "+919000012345")
        wiz.action_confirm()
        res = self.Affinity.resolve_owner(self.phone, "")
        self.assertEqual(res["owner_user_id"], self.tele_user2.id)
        aff = self.Affinity.search([("phone", "=", self.phone), ("user_id", "=", self.tele_user2.id)])
        self.assertEqual(aff.last_direction, "manual")
        self.assertIn("customer asked", self.customer.message_ids[:1].body)
        # from the ownership list, without releasing others
        wiz = self.env["pbx.telephony.set_owner.wizard"].with_user(self.manager).with_context(
            active_model="pbx.telephony.affinity", active_ids=aff.ids
        ).create({"user_id": self.tele_user.id, "release_others": False, "reason": "x"})
        wiz.action_confirm()
        owners = self.Affinity.search([("phone", "=", self.phone)]).user_id
        self.assertEqual(owners, self.tele_user | self.tele_user2)
