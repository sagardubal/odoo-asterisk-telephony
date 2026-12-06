# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from ..models.pbx_telephony_router import PbxTelephonyRouter
from .common import configure_india, public_recordings


@tagged("post_install", "-at_install", "pbx_telephony")
class TestRouteEndpoint(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        configure_india(cls.env)
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.route_token", "s3cret-token")
        icp.set_param("pbx_telephony.allowed_ips", "")  # production has one set
        icp.set_param("pbx_telephony.default_queue", "499")
        cls.team = cls.env["crm.team"].create(
            {"name": "Tele", "pbx_team_kind": "tele_sales", "pbx_queue_extension": "410"}
        )
        cls.did = cls.env["pbx.telephony.did"].create(
            {"number": "+919876520004", "mode": "shared", "team_id": cls.team.id}
        )

    def _get(self, path, headers=None, **params):
        headers = dict(headers or {})
        if "token" in params:  # the token travels in the header, never in the URL
            headers["X-PBX-Token"] = params.pop("token")
        return self.url_open(path + "?" + "&".join(f"{k}={v}" for k, v in params.items()), headers=headers)

    def test_token_in_query_string_is_refused(self):
        res = self.url_open("/pbx_telephony/route?did=9876520004&caller=9000099999&token=s3cret-token")
        self.assertEqual(res.status_code, 403)

    def test_allow_list_accepts_cidr(self):
        icp = self.env["ir.config_parameter"].sudo()
        h = {"X-PBX-Token": "s3cret-token"}
        icp.set_param("pbx_telephony.allowed_ips", "10.9.0.0/16, 127.0.0.0/8")
        self.assertEqual(self.url_open("/pbx_telephony/queues", headers=h).status_code, 200)
        icp.set_param("pbx_telephony.allowed_ips", "10.9.0.0/16, 192.0.2.7")
        self.assertEqual(self.url_open("/pbx_telephony/queues", headers=h).status_code, 403)

    def test_route_requires_token(self):
        res = self._get("/pbx_telephony/route", did="9876520004", caller="9000099999")
        self.assertEqual(res.status_code, 403)
        res = self._get("/pbx_telephony/route", did="9876520004", caller="9000099999", token="wrong")
        self.assertEqual(res.status_code, 403)

    def test_route_ok_param_and_header(self):
        res = self._get("/pbx_telephony/route", did="9876520004", caller="9000099999", token="s3cret-token")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["target_type"], "team")
        self.assertEqual(data["extension"], "410")
        self.assertIn("forward_mobile", data)
        res = self._get(
            "/pbx_telephony/route", headers={"X-PBX-Token": "s3cret-token"},
            did="9876520004", caller="9000099999", format="kv",
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("extension=410", res.text)

    def test_route_ip_allow_list(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.allowed_ips", "192.0.2.10")
        res = self._get("/pbx_telephony/route", did="9876520004", caller="1", token="s3cret-token")
        self.assertEqual(res.status_code, 403)

    def test_route_falls_back_on_error(self):
        with patch.object(
            PbxTelephonyRouter, "resolve", side_effect=RuntimeError("db down")
        ), mute_logger("odoo.addons.pbx_telephony.models.pbx_telephony_router"):
            res = self._get("/pbx_telephony/route", did="9876520004", caller="9000099999", token="s3cret-token")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["reason"], "error")
        self.assertEqual(data["extension"], "499")
        self.assertEqual(data["target_type"], "team")

    def test_call_event_endpoint(self):
        payload = {
            "event": "missed", "direction": "inbound", "caller": "9000099999",
            "did": "9876520004", "uniqueid": "ce-1",
        }
        res = self.url_open(
            "/pbx_telephony/call_event", data=json.dumps(payload),
            headers={"Content-Type": "application/json", "X-PBX-Token": "wrong"},
        )
        self.assertEqual(res.status_code, 403)
        res = self.url_open(
            "/pbx_telephony/call_event", data=json.dumps(payload),
            headers={"Content-Type": "application/json", "X-PBX-Token": "s3cret-token"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["ok"])
        self.assertTrue(self.env["voip.call"].search([("pbx_pbx_uniqueid", "=", "ce-1")]))

    def test_outbound_cid_endpoint(self):
        res = self._get("/pbx_telephony/outbound_cid", extension="999", token="s3cret-token")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["reason"], "unknown_ext")

    def test_outbound_cid_consumes_next_call_did(self):
        from odoo.tests import new_test_user

        user = new_test_user(self.env, "cidtest", groups="base.group_user")
        other = self.env["pbx.telephony.did"].create(
            {"number": "+919876520019", "mode": "shared", "team_id": self.team.id}
        )
        (self.did | other).write({"pool_user_ids": [(4, user.id)]})
        user.write({"pbx_extension": "777", "pbx_default_did_id": self.did.id})
        self.env["res.users"].with_user(user).pbx_switch_outbound_did(other.id, "test")
        first = self._get("/pbx_telephony/outbound_cid", extension="777", token="s3cret-token").json()
        second = self._get("/pbx_telephony/outbound_cid", extension="777", token="s3cret-token").json()
        self.assertEqual(first["caller_id"], "+919876520019")
        self.assertEqual(first["reason"], "next_call")
        self.assertEqual(second["caller_id"], "+919876520004")


@tagged("post_install", "-at_install", "pbx_telephony")
class TestRecordingEndpoint(HttpCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from odoo.tests import new_test_user

        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "rec-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        icp.set_param("pbx_telephony.allowed_ips", "")
        cls.agent = new_test_user(cls.env, "recagent", groups="base.group_user")
        cls.other = new_test_user(cls.env, "recother", groups="base.group_user")
        cls.boss = new_test_user(
            cls.env, "recboss", groups="base.group_user,pbx_telephony.group_manager"
        )
        public_recordings(cls.env, cls.agent)
        cls.call = cls.env["voip.call"].create(
            {"phone_number": "+919000012345", "user_id": cls.agent.id,
             "pbx_recording_file": "2026/09/21/in-1.wav", "pbx_has_recording": True}
        )

    def _fake_upstream(self):
        from unittest.mock import MagicMock

        resp = MagicMock(status_code=200, headers={"Content-Type": "audio/x-wav",
                                                   "Content-Length": "4"})
        resp.iter_content.return_value = iter([b"RIFF"])
        return resp

    def test_owner_and_manager_can_stream(self):
        import hashlib
        import hmac
        from urllib.parse import parse_qs, urlparse

        for login in ("recagent", "recboss"):
            self.authenticate(login, login)
            with patch(
                "odoo.addons.pbx_telephony.controllers.main.requests.get",
                return_value=self._fake_upstream(),
            ) as get:
                res = self.url_open(f"/pbx_telephony/recording/{self.call.id}")
            self.assertEqual(res.status_code, 200, login)
            self.assertEqual(res.content, b"RIFF")
            self.assertEqual(res.headers["Content-Type"], "audio/x-wav")
            url = get.call_args.args[0]
            self.assertTrue(url.startswith("http://192.0.2.10:8765/recording?"))
            q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
            self.assertEqual(q["file"], "2026/09/21/in-1.wav")
            expected = hmac.new(b"rec-secret", f"{q['file']}\n{q['exp']}".encode(),
                                hashlib.sha256).hexdigest()
            self.assertEqual(q["sig"], expected)
            # the signed URL never reaches the browser
            self.assertNotIn("sig=", res.text)

    def test_other_agent_gets_404_and_no_upstream_call(self):
        self.authenticate("recother", "recother")
        with patch("odoo.addons.pbx_telephony.controllers.main.requests.get") as get, \
                mute_logger("odoo.http"):
            res = self.url_open(f"/pbx_telephony/recording/{self.call.id}")
        self.assertEqual(res.status_code, 404)
        get.assert_not_called()

    def test_anonymous_redirected_to_login(self):
        res = self.url_open(f"/pbx_telephony/recording/{self.call.id}", allow_redirects=False)
        self.assertIn(res.status_code, (302, 303))

    def test_recording_filename_hidden_from_agents(self):
        fields = self.env["voip.call"].with_user(self.agent).fields_get()
        self.assertNotIn("pbx_recording_file", fields)

    def test_queues_endpoint_token(self):
        self.env["ir.config_parameter"].sudo().set_param("pbx_telephony.route_token", "tok")
        self.assertEqual(self.url_open("/pbx_telephony/queues", headers={"X-PBX-Token": "bad"}).status_code, 403)
        res = self.url_open("/pbx_telephony/queues", headers={"X-PBX-Token": "tok"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("queues", res.json())
