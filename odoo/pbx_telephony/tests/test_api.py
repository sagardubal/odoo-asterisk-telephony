# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Call API v1 (controllers/api.py). The PBX connector is mocked
(requests.post), as in test_devices_c2c; the test client itself goes
through a requests.Session, which the mock does not touch."""

import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import HttpCase, tagged

from .common import PbxTelephonyCase, public_recordings

API = "/pbx_telephony/api/v1"


def _connector(accepted=True, status=200):
    resp = MagicMock(status_code=status, content=b"x")
    resp.json.return_value = {"accepted": accepted}
    return resp


@tagged("post_install", "-at_install", "pbx_telephony")
class TestCallApi(HttpCase, PbxTelephonyCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("pbx_telephony.connector_url", "http://192.0.2.10:8765")
        icp.set_param("pbx_telephony.recording_secret", "conn-secret")
        icp.set_param("pbx_telephony.connector_token", "conn-token")
        Device = cls.env["pbx.telephony.device"]
        Device.with_context(active_test=False).search(
            [("extension", "in", ["861", "862", "863", "864"])]).unlink()
        cls.team_api = cls.env["crm.team"].create(
            {"name": "Telecalling", "pbx_team_kind": "tele_sales", "pbx_queue_extension": "430"}
        )
        cls.agents = cls.env["res.users"]
        for n in range(1, 4):
            user = cls._make_user(f"t_api{n}", f"56{n}", cls.team_api)
            device = Device.create({"user_id": user.id, "kind": "analog", "extension": f"86{n}"})
            user.pbx_c2c_device_id = device
            cls.agents |= user
        cls.a1, cls.a2, cls.a3 = cls.agents
        public_recordings(cls.env, cls.agents)
        Did = cls.env["pbx.telephony.did"]
        cls.did_default = Did.create({"number": "+919876520013", "name": "Tele default",
                                      "mode": "shared", "team_id": cls.team_api.id})
        cls.did_api = Did.create({"number": "+919876520014", "name": "Campaign line",
                                  "mode": "shared", "team_id": cls.team_api.id})
        cls.did_flagged = Did.create({"number": "+919876520015", "name": "Flagged",
                                      "mode": "shared", "team_id": cls.team_api.id,
                                      "state": "flagged"})
        (cls.did_default | cls.did_api).write({"pool_user_ids": [(4, cls.a1.id)]})
        cls.a1.pbx_default_did_id = cls.did_default
        Key = cls.env["pbx.telephony.api_key"]
        cls.key1 = Key.create({"name": "Telecalling App", "team_ids": [(6, 0, cls.team_api.ids)]})
        ctx = cls.key1.action_generate_key()["context"]
        cls.token1, cls.secret1 = ctx["default_api_key"], ctx["default_webhook_secret"]
        cls.key2 = Key.create({"name": "Other system"})
        cls.token2 = cls.key2.action_generate_key()["context"]["default_api_key"]

    # ------------------------------------------------------------------
    def _api(self, method, path, token=None, body=None, params=None, raw=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        url = self.base_url() + API + path
        if method == "POST":
            headers["Content-Type"] = "application/json"
            data = raw if raw is not None else json.dumps(body or {})
            return self.opener.post(url, data=data, headers=headers, timeout=30)
        return self.opener.get(url, params=params, headers=headers, timeout=30)

    def _call(self, body, token=None, connector=None):
        with patch("requests.post", return_value=connector or _connector()) as post:
            res = self._api("POST", "/calls", token or self.token1, body)
        return res, post

    def _hang_up(self, res):
        """The agent is free again (else they count as busy)."""
        self.env["voip.call"].browse(res.json()["call_id"]).state = "terminated"

    # ------------------------------------------------------------------

    def test_docs_page_without_key(self):
        """the base URL and /docs show the API reference, no key needed."""
        for path in (API, f"{API}/docs"):
            resp = self.url_open(path, allow_redirects=False)
            self.assertIn(resp.status_code, (301, 302, 303), path)
            self.assertTrue(resp.headers["Location"].endswith("/pbx_telephony/static/api/call-api.html"))
        page = self.url_open("/pbx_telephony/static/api/call-api.html")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Call API v1", page.text)
        self.assertIn("POST /calls", page.text)
    def test_auth(self):
        self.assertEqual(self._api("GET", "/lines").status_code, 401)
        res = self._api("GET", "/lines", token="pbx_live_" + "x" * 40)
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["error"], "unauthorized")
        self.assertIn("Bearer", res.headers.get("WWW-Authenticate", ""))
        self.assertEqual(self._api("GET", "/lines", token=self.token1).status_code, 200)
        self.assertTrue(self.key1.last_used_at)
        self.key1.allowed_ips = "10.9.9.9"
        res = self._api("GET", "/lines", token=self.token1)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["error"], "forbidden_ip")
        self.key1.allowed_ips = "10.9.9.9, 127.0.0.1"
        self.assertEqual(self._api("GET", "/lines", token=self.token1).status_code, 200)
        self.key1.allowed_ips = "10.9.0.0/16, 127.0.0.0/8"  # CIDR ranges
        self.assertEqual(self._api("GET", "/lines", token=self.token1).status_code, 200)
        with self.assertRaises(ValidationError):
            self.key1.allowed_ips = "not-an-ip"
        self.key1.allowed_ips = "10.9.9.9, 127.0.0.1"
        self.key1.active = False
        self.assertEqual(self._api("GET", "/lines", token=self.token1).status_code, 401)

    def test_key_shown_once(self):
        key = self.env["pbx.telephony.api_key"].create({"name": "Shown once"})
        self.assertFalse(key.has_key)
        action = key.action_generate_key()
        token = action["context"]["default_api_key"]
        secret = action["context"]["default_webhook_secret"]
        self.assertRegex(token, r"^pbx_live_[A-Za-z0-9_-]{40}$")
        self.assertEqual(key.key_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(key.key_prefix, token[:17])
        self.assertTrue(key.has_key)
        stored = key.read()[0]
        self.assertFalse([k for k, v in stored.items() if isinstance(v, str) and token in v])
        # the dialog never saves the plaintext
        reveal = self.env["pbx.telephony.api_key.reveal"].with_context(
            **{f"default_{k}": v for k, v in (("api_key", token), ("webhook_secret", secret))}
        ).create({"api_key_id": key.id})
        self.assertFalse(reveal.api_key or reveal.webhook_secret)
        self.env.cr.execute("SELECT api_key, webhook_secret FROM pbx_telephony_api_key_reveal "
                            "WHERE id = %s", (reveal.id,))
        self.assertEqual(self.env.cr.fetchone(), (None, None))
        # regenerate: the old key stops working
        self.assertEqual(self._api("GET", "/lines", token=token).status_code, 200)
        new = key.action_generate_key()["context"]["default_api_key"]
        self.assertNotEqual(new, token)
        self.assertEqual(self._api("GET", "/lines", token=token).status_code, 401)
        self.assertEqual(self._api("GET", "/lines", token=new).status_code, 200)

    def test_create_by_agent(self):
        res, post = self._call({"agent": "561", "to": "99900 12345", "reference": "LEAD-7",
                                "metadata": {"lead_id": 7, "campaign": "Diwali"}})
        self.assertEqual(res.status_code, 202, res.text)
        data = res.json()
        self.assertEqual(data["status"], "ringing_agent")
        self.assertEqual(data["agent"], {"extension": "561", "name": self.a1.name})
        self.assertEqual(data["line"]["id"], self.did_default.id)
        call = self.env["voip.call"].browse(data["call_id"])
        self.assertEqual((call.user_id, call.state, call.pbx_source),
                         (self.a1, "calling", "click_to_call"))
        self.assertEqual((call.pbx_api_key_id, call.pbx_api_reference), (self.key1, "LEAD-7"))
        self.assertEqual(call.phone_number, "+919990012345")
        payload = post.call_args.kwargs["json"]
        self.assertEqual((payload["device"], payload["desk_ext"], payload["number"]),
                         ("Local/861@from-internal/n", "561", "09990012345"))
        got = self._api("GET", f"/calls/{call.id}", self.token1).json()
        self.assertEqual(got["metadata"], {"lead_id": 7, "campaign": "Diwali"})
        self.assertEqual((got["status"], got["reference"], got["to"]),
                         ("ringing_agent", "LEAD-7", "+919990012345"))
        self.assertTrue(got["started_at"].endswith("+05:30"))
        # progress from the connector
        self.env["res.users"]._pbx_c2c_status({"id": call.id, "stage": "desk", "status": "answered"})
        self.assertEqual(call._pbx_api_json()["status"], "ringing_customer")
        self.env["res.users"]._pbx_c2c_status({"id": call.id, "stage": "customer", "status": "ANSWER"})
        self.assertEqual(call._pbx_api_json()["status"], "answered")
        # agent by Odoo login
        res, __ = self._call({"agent": "t_api2", "to": "+91 99900 12346"})
        self.assertEqual(res.json()["agent"]["extension"], "562")

    def test_create_validation(self):
        cases = [
            ({"agent": "561", "to": "101"}, 422, "invalid_number"),
            ({"agent": "561", "to": "+0123456789"}, 422, "invalid_number"),
            ({"agent": "561", "to": "9990012345", "reference": "x" * 65}, 422, "invalid_reference"),
            ({"agent": "561", "to": "9990012345", "metadata": {"a": "x" * 2100}}, 422, "invalid_metadata"),
            ({"agent": "561", "to": "9990012345", "metadata": [1]}, 422, "invalid_metadata"),
            ({"agent": "561", "to": "9990012345", "callback_url": "http://example.com/x"}, 422,
             "invalid_callback_url"),
            ({"to": "9990012345"}, 422, "team_required"),
            ({"agent": "999", "to": "9990012345"}, 404, "agent_not_found"),
            ({"agent": "201", "to": "9990012345"}, 403, "agent_not_allowed"),  # not in key's teams
            ({"team": "Sales West", "to": "9990012345"}, 403, "team_not_allowed"),
            ({"agent": "561", "to": "9990012345", "line": self.did_flagged.id}, 422, "line_not_usable"),
        ]
        for body, status, code in cases:
            res, post = self._call(body)
            self.assertEqual((res.status_code, res.json()["error"]), (status, code), body)
            post.assert_not_called()
        with patch("requests.post"):
            res = self._api("POST", "/calls", self.token1, raw="{not json")
        self.assertEqual((res.status_code, res.json()["error"]), (400, "invalid_json"))
        # the connector refuses: 502 and nothing is left behind
        before = self.env["voip.call"].search_count([])
        res, __ = self._call({"agent": "561", "to": "9990012345", "line": self.did_api.id},
                             connector=_connector(accepted=False))
        self.assertEqual((res.status_code, res.json()["error"]), (502, "pbx_unavailable"))
        self.assertEqual(self.env["voip.call"].search_count([]), before)
        self.assertFalse(self.a1.pbx_outbound_did_id)

    def test_round_robin(self):
        body = {"team": "telecalling", "to": "9990012345"}
        picked = []
        for __ in range(4):
            res, __ = self._call(body)
            self.assertEqual(res.status_code, 202, res.text)
            picked.append(res.json()["agent"]["extension"])
            self._hang_up(res)
        self.assertEqual(picked, ["561", "562", "563", "561"])  # wraps around
        self.assertEqual(self.team_api.pbx_rr_last_user_id, self.a1)
        # a2 does not take API calls, a3 is on a call: a1 again
        self.a2.pbx_api_available = False
        busy = self.env["voip.call"].create(
            {"phone_number": "+919000000001", "user_id": self.a3.id, "state": "ongoing"})
        res, __ = self._call({"team": self.team_api.id, "to": "9990012345"})
        self.assertEqual(res.json()["agent"]["extension"], "561")
        # a1 is busy with that call now: nobody left
        res, post = self._call(body)
        self.assertEqual((res.status_code, res.json()["error"]), (409, "no_agent_available"))
        post.assert_not_called()
        # an old stuck "ongoing" row (> 30 min) does not block the agent
        self.env.cr.execute("UPDATE voip_call SET create_date = %s WHERE id = %s",
                            (fields.Datetime.now() - timedelta(hours=1), busy.id))
        busy.invalidate_recordset()
        res, __ = self._call(body)
        self.assertEqual(res.json()["agent"]["extension"], "563")
        # a user without a click-to-call device is skipped as well
        self.env["voip.call"].browse(res.json()["call_id"]).state = "terminated"
        self.a3.pbx_c2c_device_id = False
        self.env["voip.call"].search([("user_id", "=", self.a1.id)]).state = "terminated"
        res, __ = self._call(body)
        self.assertEqual(res.json()["agent"]["extension"], "561")
        # explicit agent who switched API calls off
        res, __ = self._call({"agent": "562", "to": "9990012345"})
        self.assertEqual((res.status_code, res.json()["error"]), (409, "agent_unavailable"))

    def test_line(self):
        res, __ = self._call({"agent": "561", "to": "9990012345", "line": self.did_api.id})
        self.assertEqual(res.status_code, 202, res.text)
        self.assertEqual(res.json()["line"]["number"], "+919876520014")
        self.assertEqual(self.a1.pbx_outbound_did_id, self.did_api)
        log = self.env["pbx.telephony.did.log"].search(
            [("user_id", "=", self.a1.id), ("event", "=", "switch")], limit=1)
        self.assertEqual((log.did_id, log.from_did_id, log.reason, log.phone),
                         (self.did_api, self.did_default, "API", "+919990012345"))
        # the PBX asks for the caller ID when the customer leg dials: used up
        cid = self.Router.outbound_caller_id("561")
        self.assertEqual((cid["caller_id"], cid["reason"]), ("+919876520014", "next_call"))
        self.assertFalse(self.a1.pbx_outbound_did_id)
        self.assertTrue(log.used_date)
        self._hang_up(res)
        # by number; a line outside the agent's pool is refused
        res, __ = self._call({"agent": "562", "to": "9990012345", "line": "+91 98765 20014"})
        self.assertEqual((res.status_code, res.json()["error"]), (422, "line_not_allowed"))
        # round robin only picks agents allowed to use the line
        self.did_api.pool_user_ids = [(4, self.a3.id)]
        self.a1.pbx_api_available = False
        res, __ = self._call({"team": "Telecalling", "to": "9990012345", "line": "919876520014"})
        self.assertEqual(res.json()["agent"]["extension"], "563")
        self.assertEqual(res.json()["line"]["id"], self.did_api.id)  # a3's only line

    def test_get_and_list_scoped_to_key(self):
        res, __ = self._call({"agent": "561", "to": "9990012345", "reference": "R-1"})
        call_id = res.json()["call_id"]
        self.assertEqual(self._api("GET", f"/calls/{call_id}", self.token1).status_code, 200)
        other = self._api("GET", f"/calls/{call_id}", self.token2)
        self.assertEqual((other.status_code, other.json()["error"]), (404, "not_found"))
        # a click-to-call from Odoo itself is not visible through the API
        with patch("requests.post", return_value=_connector()):
            own = self.env["res.users"].with_user(self.a2).pbx_click_to_call("9990012345")
        self.assertEqual(self._api("GET", f"/calls/{own['call_id']}", self.token1).status_code, 404)
        self._call({"agent": "562", "to": "9990012346", "reference": "R-2"})
        listed = self._api("GET", "/calls", self.token1, params={"reference": "R-1"}).json()
        self.assertEqual([c["call_id"] for c in listed["calls"]], [call_id])
        listed = self._api("GET", "/calls", self.token1, params={"limit": 500}).json()
        self.assertEqual(listed["count"], 2)
        since = (fields.Datetime.now() + timedelta(hours=6)).isoformat()  # future, IST
        listed = self._api("GET", "/calls", self.token1, params={"since": since}).json()
        self.assertEqual(listed["count"], 0)
        self.assertEqual(self._api("GET", "/calls", self.token2).json()["count"], 0)
        res = self._api("GET", "/calls", self.token1, params={"since": "yesterday"})
        self.assertEqual((res.status_code, res.json()["error"]), (400, "invalid_since"))

    def test_lines_and_agents(self):
        lines = self._api("GET", "/lines", self.token1).json()["lines"]
        by_id = {line["id"]: line for line in lines}
        self.assertIn(self.did_api.id, by_id)
        self.assertNotIn(self.did_flagged.id, by_id)
        self.assertNotIn(self.did_care.id, by_id)  # another team's line
        self.assertEqual(by_id[self.did_api.id]["team"]["name"], "Telecalling")
        self.assertEqual(by_id[self.did_api.id]["agents"], ["561"])
        self.assertEqual(by_id[self.did_api.id]["line_type"], "plivo")
        # a key without teams sees every usable line
        all_lines = self._api("GET", "/lines", self.token2).json()["lines"]
        self.assertIn(self.did_care.id, [line["id"] for line in all_lines])

        self.a2.pbx_api_available = False
        self.a3.pbx_c2c_device_id = False
        agents = self._api("GET", "/agents", self.token1).json()["agents"]
        rows = {a["extension"]: a for a in agents}
        self.assertEqual(set(rows), {"561", "562", "563"})
        self.assertEqual((rows["561"]["available"], rows["561"]["has_c2c_device"]), (True, True))
        self.assertFalse(rows["562"]["available"])
        self.assertFalse(rows["563"]["has_c2c_device"])
        self.assertEqual(rows["561"]["team"], {"id": self.team_api.id, "name": "Telecalling"})
        self.env["voip.call"].create({"phone_number": "+919000000001", "user_id": self.a1.id})
        rows = {a["extension"]: a for a in
                self._api("GET", "/agents", self.token1, params={"team": "Telecalling"}).json()["agents"]}
        self.assertFalse(rows["561"]["available"])  # on a call
        res = self._api("GET", "/agents", self.token1, params={"team": self.team_sales.id})
        self.assertEqual((res.status_code, res.json()["error"]), (403, "team_not_allowed"))
        tele = self._api("GET", "/agents", self.token2, params={"team": "Tele Sales"}).json()["agents"]
        self.assertIn("301", [a["extension"] for a in tele])

    def test_webhook_signed_and_retried(self):
        res, __ = self._call({"agent": "561", "to": "9990012345", "reference": "W-1",
                              "callback_url": "https://hooks.example.com/pbx"})
        call = self.env["voip.call"].browse(res.json()["call_id"])
        self.assertFalse(call.pbx_webhook_state)
        # the PBX record completes the call: webhook queued, not sent inline
        with patch("requests.post") as post:
            ev = self.Router.record_call_event({
                "uniqueid": "api-1", "direction": "outbound", "caller": "919990012345",
                "extension": "561", "endpoint": "861", "answered": 1, "duration": 65,
                "ring_seconds": 8, "trunk": "Plivo", "tags": f"C2C-{call.id}-561",
                "recording": "2026/09/28/out-api-1.wav", "start": "2026-09-28 05:00:00",
            })
        post.assert_not_called()
        self.assertEqual(ev["call_id"], call.id)
        self.assertEqual((call.pbx_webhook_state, call.pbx_did_id), ("pending", self.did_default))
        Call = self.env["voip.call"]
        with patch("requests.post", return_value=MagicMock(status_code=500)) as post:
            Call._cron_pbx_api_webhooks()
        self.assertEqual(post.call_count, 1)
        self.assertEqual((call.pbx_webhook_state, call.pbx_webhook_attempts), ("pending", 1))
        self.assertGreater(call.pbx_webhook_next_at, fields.Datetime.now())
        with patch("requests.post") as post:
            Call._cron_pbx_api_webhooks()  # not due yet
        post.assert_not_called()
        call.pbx_webhook_next_at = fields.Datetime.now() - timedelta(seconds=1)
        with patch("requests.post", return_value=MagicMock(status_code=204)) as post:
            Call._cron_pbx_api_webhooks()
        self.assertEqual((call.pbx_webhook_state, call.pbx_webhook_attempts), ("sent", 2))
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://hooks.example.com/pbx")
        self.assertEqual(kwargs["timeout"], 5)
        body = kwargs["data"]
        expected = hmac.new(self.secret1.encode(), body, hashlib.sha256).hexdigest()
        self.assertEqual(kwargs["headers"]["X-PBX-Signature"], f"sha256={expected}")
        self.assertEqual(kwargs["headers"]["X-PBX-Event"], "call.completed")
        data = json.loads(body)
        self.assertEqual((data["event"], data["call_id"], data["status"], data["reference"]),
                         ("call.completed", call.id, "completed", "W-1"))
        self.assertEqual((data["duration"], data["recording_available"]), (65, True))
        self.assertEqual(data["answered_at"], "2026-09-28T10:30:08+05:30")
        self.assertEqual(data["ended_at"], "2026-09-28T10:31:13+05:30")
        self.assertTrue(data["recording_url"].endswith(f"/api/v1/calls/{call.id}/recording"))

    def test_webhook_gives_up_and_desk_failure(self):
        self.key1.callback_url = "http://10.0.8.50:8080/hook"  # LAN http is allowed
        res, __ = self._call({"agent": "561", "to": "9990012345"})
        call = self.env["voip.call"].browse(res.json()["call_id"])
        Users = self.env["res.users"]
        with patch.object(type(Users), "_bus_send"):
            Users._pbx_c2c_status({"id": call.id, "stage": "desk", "status": "no_answer"})
        self.assertEqual(call.pbx_webhook_state, "pending")
        self.assertEqual(call._pbx_api_json()["status"], "failed")
        self.assertEqual(call._pbx_api_json()["reason"], "agent_no_answer")
        for attempt in range(1, 6):
            call.pbx_webhook_next_at = fields.Datetime.now() - timedelta(seconds=1)
            with patch("requests.post", side_effect=requests.ConnectionError()) as post:
                self.env["voip.call"]._cron_pbx_api_webhooks()
            self.assertEqual(post.call_args.args[0], "http://10.0.8.50:8080/hook")
            self.assertEqual(call.pbx_webhook_attempts, attempt)
        self.assertEqual(call.pbx_webhook_state, "failed")
        self.assertEqual(call.pbx_webhook_error, "ConnectionError")
        # no URL at all: nothing is queued
        self.key1.callback_url = False
        res, __ = self._call({"agent": "562", "to": "9990012345"})
        call2 = self.env["voip.call"].browse(res.json()["call_id"])
        with patch.object(type(Users), "_bus_send"):
            Users._pbx_c2c_status({"id": call2.id, "stage": "desk", "status": "busy"})
        self.assertFalse(call2.pbx_webhook_state)

    def test_recording(self):
        res, __ = self._call({"agent": "561", "to": "9990012345"})
        call_id = res.json()["call_id"]
        missing = self._api("GET", f"/calls/{call_id}/recording", self.token1)
        self.assertEqual((missing.status_code, missing.json()["error"]), (404, "no_recording"))
        self.Router.record_call_event({
            "uniqueid": "api-rec", "direction": "outbound", "caller": "919990012345",
            "extension": "561", "answered": 1, "duration": 30, "tags": f"C2C-{call_id}-561",
            "recording": "2026/09/28/out-rec.wav",
        })
        upstream = MagicMock(status_code=200, headers={"Content-Type": "audio/wav",
                                                       "Content-Length": "8"})
        upstream.iter_content.return_value = iter([b"RIFFdata"])
        with patch("requests.get", return_value=upstream) as get:
            res = self._api("GET", f"/calls/{call_id}/recording", self.token1)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, b"RIFFdata")
        self.assertIn("file=2026%2F09%2F28%2Fout-rec.wav", get.call_args.args[0])
        with patch("requests.get") as get:
            other = self._api("GET", f"/calls/{call_id}/recording", self.token2)
        self.assertEqual(other.status_code, 404)
        get.assert_not_called()

    def test_private_recording_not_served(self):
        """a private recording is never available to the API."""
        self.env["pbx.telephony.person"].search([("user_id", "=", self.a1.id)]).with_context(
            pbx_no_sync=True).private_recordings = True
        res, __ = self._call({"agent": "561", "to": "9990012345"})
        call_id = res.json()["call_id"]
        self.Router.record_call_event({
            "uniqueid": "api-priv", "direction": "outbound", "caller": "919990012345",
            "extension": "561", "answered": 1, "duration": 30, "tags": f"C2C-{call_id}-561",
            "recording": "2026/10/03/out-priv.wav",
        })
        call = self.env["voip.call"].browse(call_id)
        self.assertTrue(call.pbx_has_recording and call.pbx_recording_private)
        data = self._api("GET", f"/calls/{call_id}", self.token1).json()
        self.assertEqual((data["recording_available"], data["recording_url"]), (False, None))
        listed = self._api("GET", "/calls", self.token1, params={"limit": 100}).json()
        row = [c for c in listed["calls"] if c["call_id"] == call_id][0]
        self.assertFalse(row["recording_available"])
        with patch("requests.get") as get:
            rec = self._api("GET", f"/calls/{call_id}/recording", self.token1)
        self.assertEqual((rec.status_code, rec.json()["error"]), (404, "no_recording"))
        get.assert_not_called()

    def test_click_to_call_rpc_unchanged(self):
        # the phone widget's RPC still answers without the API error code
        with patch("requests.post", return_value=_connector()):
            res = self.env["res.users"].with_user(self.a1).pbx_click_to_call("9990012345")
        self.assertEqual(set(res), {"ok", "call_id", "message"})
        res = self.env["res.users"].with_user(self.a1).pbx_click_to_call("abc")
        self.assertEqual(set(res), {"ok", "message"})
