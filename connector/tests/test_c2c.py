import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from pbx_connector.c2c import ClickToCall, validate
from pbx_connector.odoo import OdooClient
from pbx_connector.recordings import make_server

from .helpers import FakeOdoo, make_cfg
from .test_messaging import FakeAMIServer


class FakeAMIOriginate(FakeAMIServer):
    """Adds Originate: OriginateResponse(reason) and the [c2c] UserEvent."""

    def __init__(self, reason="4", customer="ANSWER"):
        self.reason, self.customer = reason, customer
        super().__init__([])

    def _client(self, conn):
        conn.sendall(b"Asterisk Call Manager/9.0.0\r\n")
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"\r\n\r\n" in buf:
                raw, buf = buf.split(b"\r\n\r\n", 1)
                msg = dict(l.split(": ", 1) for l in raw.decode().split("\r\n") if ": " in l)
                self.actions.append(msg)
                aid = msg.get("ActionID", "")
                if msg.get("Action") == "Login":
                    conn.sendall(f"Response: Success\r\nActionID: {aid}\r\n\r\n".encode())
                elif msg.get("Action") == "Originate":
                    conn.sendall(f"Response: Success\r\nActionID: {aid}\r\nMessage: Originate successfully queued\r\n\r\n".encode())
                    ok = "Success" if self.reason == "4" else "Failure"
                    conn.sendall(f"Event: OriginateResponse\r\nActionID: {aid}\r\nResponse: {ok}\r\nReason: {self.reason}\r\n\r\n".encode())
                    if self.reason == "4":
                        cid = msg["Variable"].split("DP_C2C_ID=")[1].split(",")[0]
                        conn.sendall(f"Event: UserEvent\r\nUserEvent: PbxC2C\r\nID: {cid}\r\nStatus: {self.customer}\r\n\r\n".encode())
                elif msg.get("Action") == "Logoff":
                    conn.close()
                    return


class TestClickToCall(unittest.TestCase):
    def setUp(self):
        self.odoo = FakeOdoo()

    def tearDown(self):
        self.odoo.close()

    def _run(self, reason, customer="ANSWER"):
        ami = FakeAMIOriginate(reason, customer)
        cfg = make_cfg(base_url=self.odoo.url, ami_port=ami.port, ami_user="u", ami_secret="s3")
        job, _ = validate({"id": 41, "device": "Local/339@from-internal/n",
                           "desk_ext": "139", "number": "09990012345", "name": "Alice"})
        result = ClickToCall(cfg, OdooClient(cfg)).run(job)
        ami.close()
        return result, ami

    def test_desk_answers_customer_answers(self):
        result, ami = self._run("4")
        self.assertEqual(result, "answer")
        orig = next(a for a in ami.actions if a.get("Action") == "Originate")
        self.assertEqual(orig["Channel"], "Local/339@from-internal/n")
        self.assertEqual((orig["Context"], orig["Exten"]), ("c2c", "09990012345"))
        self.assertIn("DP_C2C_ID=41", orig["Variable"])
        self.assertIn("DP_C2C_EXT=139", orig["Variable"])
        statuses = [(r["json"]["stage"], r["json"]["status"]) for r in self.odoo.requests]
        self.assertEqual(statuses, [("desk", "answered"), ("customer", "answer")])

    def test_desk_busy_or_no_answer(self):
        for reason, expected in (("5", "busy"), ("3", "no_answer"), ("0", "failed")):
            self.odoo.requests.clear()
            result, _ = self._run(reason)
            self.assertEqual(result, expected)
            self.assertEqual([r["json"]["status"] for r in self.odoo.requests], [expected])

    def test_ami_down(self):
        cfg = make_cfg(base_url=self.odoo.url, ami_port=9, ami_user="u", ami_secret="s3")
        job, _ = validate({"id": 1, "device": "PJSIP/119", "desk_ext": "119", "number": "09990012345"})
        self.assertEqual(ClickToCall(cfg, OdooClient(cfg)).run(job), "failed")
        self.assertEqual(self.odoo.requests[0]["json"]["status"], "failed")

    def test_validation(self):
        good = {"id": 1, "device": "PJSIP/119", "desk_ext": "119", "number": "09990012345"}
        self.assertTrue(validate(good)[0])
        for bad in ({"device": "PJSIP/119,30)"}, {"number": "0982;5"}, {"desk_ext": "x"}, {"id": "a"}):
            self.assertIsNone(validate({**good, **bad})[0], bad)
        for internal in ("991171", "101", "800"):  # colleague extensions
            self.assertTrue(validate({**good, "number": internal})[0], internal)
        for bad_len in ("1", "1234567890123456"):
            self.assertIsNone(validate({**good, "number": bad_len})[0], bad_len)


class TestC2CEndpoint(unittest.TestCase):
    def setUp(self):
        self.started = []
        fake = type("C", (), {"start": lambda s, job: self.started.append(job)})()
        self.cfg = make_cfg(rec_secret="sign-secret", rec_admin_token="conn-secret", rec_bind="127.0.0.1", rec_port=0,
                            rec_allowed_ips=["127.0.0.1"], ami_user="u",
                            monitor_dir=tempfile.mkdtemp())
        self.server = make_server(self.cfg, fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/c2c"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post(self, body, token="conn-secret"):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-PBX-Connector-Token": token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_auth_and_accept(self):
        body = {"id": 7, "device": "PJSIP/119", "desk_ext": "119", "number": "09990012345"}
        self.assertEqual(self._post(body, "wrong")[0], 403)
        self.assertEqual(self._post({**body, "device": "PJSIP/1,,9"})[0], 400)
        status, data = self._post(body)
        self.assertEqual((status, data), (200, {"accepted": True}))
        self.assertEqual(self.started[0]["device"], "PJSIP/119")
        self.cfg.rec_allowed_ips = ["10.0.8.107"]
        self.assertEqual(self._post(body)[0], 403)


class TestTtsEndpoint(TestC2CEndpoint):
    def test_tts(self):
        from unittest import mock
        self.url = self.url.replace("/c2c", "/tts")
        self.assertEqual(self._post({"text": "Closed"}, "wrong")[0], 403)
        self.assertEqual(self._post({"text": "  "})[0], 400)
        with mock.patch("pbx_connector.c2c.Tts.sound", return_value="tts/0123456789abcdef") as snd:
            status, data = self._post({"text": "Our office is closed <now>."})
        self.assertEqual((status, data["sound"]), (200, "tts/0123456789abcdef"))
        self.assertEqual(snd.call_args.args[0], "Our office is closed now .")
        with mock.patch("pbx_connector.c2c.Tts.sound", return_value=""):
            self.assertEqual(self._post({"text": "x"})[0], 500)


class FakeAMITargets(FakeAMIOriginate):
    """One OriginateResponse reason per Originate (in order); for each answered
    leg, the [c2c] UserEvents listed in ``events`` (popped in order)."""

    def __init__(self, reasons, events):
        self.reasons, self.events = list(reasons), [list(e) for e in events]
        FakeAMIServer.__init__(self, [])

    def _client(self, conn):
        conn.sendall(b"Asterisk Call Manager/9.0.0\r\n")
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"\r\n\r\n" in buf:
                raw, buf = buf.split(b"\r\n\r\n", 1)
                msg = dict(l.split(": ", 1) for l in raw.decode().split("\r\n") if ": " in l)
                self.actions.append(msg)
                aid = msg.get("ActionID", "")
                if msg.get("Action") == "Login":
                    conn.sendall(f"Response: Success\r\nActionID: {aid}\r\n\r\n".encode())
                elif msg.get("Action") == "Originate":
                    reason = self.reasons.pop(0)
                    conn.sendall(f"Response: Success\r\nActionID: {aid}\r\nMessage: queued\r\n\r\n".encode())
                    ok = "Success" if reason == "4" else "Failure"
                    conn.sendall(f"Event: OriginateResponse\r\nActionID: {aid}\r\nResponse: {ok}\r\nReason: {reason}\r\n\r\n".encode())
                    if reason == "4":
                        cid = msg["Variable"].split("DP_C2C_ID=")[1].split(",")[0]
                        for status in self.events.pop(0):
                            conn.sendall(f"Event: UserEvent\r\nUserEvent: PbxC2C\r\nID: {cid}\r\nStatus: {status}\r\n\r\n".encode())
                elif msg.get("Action") == "Logoff":
                    conn.close()
                    return


class FakeTts:
    def __init__(self):
        self.texts = []

    def sound(self, text):
        self.texts.append(text)
        return f"tts/{len(self.texts)}"


class TestTargets(unittest.TestCase):
    TARGETS = [
        {"dial": "Local/99188@ring-device/n", "label": "Odoo phone 99188", "kind": "device"},
        {"dial": "Local/09876520003@from-internal/n", "label": "Mobile 99747", "kind": "mobile"},
    ]

    def setUp(self):
        self.odoo = FakeOdoo()

    def tearDown(self):
        self.odoo.close()

    def _run(self, reasons, events, announce="web lead lead for red chilli powder.", extra=None, **cfgkw):
        ami = FakeAMITargets(reasons, events)
        cfg = make_cfg(base_url=self.odoo.url, ami_port=ami.port, ami_user="u", ami_secret="s3", **cfgkw)
        job, err = validate({"id": 9, "desk_ext": "109", "number": "09990012345",
                             "targets": self.TARGETS, "announce": announce, **(extra or {})})
        self.assertTrue(job, err)
        tts = FakeTts()
        result = ClickToCall(cfg, OdooClient(cfg), tts=tts).run(job)
        ami.close()
        origs = [a for a in ami.actions if a.get("Action") == "Originate"]
        posts = [r["json"] for r in self.odoo.requests]
        return result, origs, posts, tts

    def test_first_target_answers(self):
        result, origs, posts, tts = self._run(["4"], [["CONNECTING", "ANSWER"]])
        self.assertEqual(result, "answer")
        self.assertEqual(len(origs), 1)
        self.assertEqual(origs[0]["Channel"], "Local/99188@ring-device/n")
        self.assertEqual(origs[0]["Timeout"], "20000")
        self.assertIn("DP_C2C_ANN=tts/1", origs[0]["Variable"])
        self.assertIn("DP_C2C_CONFIRM=,", origs[0]["Variable"])
        self.assertEqual(tts.texts, ["web lead lead for red chilli powder."])
        self.assertEqual([(p["stage"], p["status"], p.get("target")) for p in posts],
                         [("desk", "answered", "Odoo phone 99188"), ("customer", "answer", None)])

    def test_offline_device_falls_to_mobile_with_confirm(self):
        result, origs, posts, _ = self._run(["0", "4"], [["CONNECTING", "BUSY"]], c2c_mobile_confirm=True)
        self.assertEqual(result, "busy")
        self.assertEqual([o["Channel"] for o in origs],
                         ["Local/99188@ring-device/n", "Local/09876520003@from-internal/n"])
        mob = origs[1]
        self.assertEqual(mob["Timeout"], "30000")
        self.assertIn("DP_C2C_CONFIRM=1", mob["Variable"])
        self.assertIn("DP_C2C_PROMPT=tts/2", mob["Variable"])
        self.assertIn("__AMPUSER=109", mob["Variable"])
        self.assertEqual(mob["CallerID"], '"109" <109>')
        self.assertEqual([(p["stage"], p["status"], p.get("target")) for p in posts],
                         [("desk", "answered", "Mobile 99747"), ("customer", "busy", None)])

    def test_mobile_not_confirmed_then_nothing_left(self):
        result, origs, posts, _ = self._run(["3", "4"], [["NOCONFIRM"]], c2c_mobile_confirm=True)
        self.assertEqual(result, "no_answer")
        self.assertEqual(len(origs), 2)
        self.assertEqual(posts, [{"id": 9, "stage": "desk", "status": "no_answer", "tried": 2}])

    def test_confirm_off_and_no_announcement(self):
        result, origs, posts, tts = self._run(["0", "4"], [["CONNECTING", "ANSWER"]],
                                              announce="")  # default: no press 1
        self.assertEqual(result, "answer")
        self.assertEqual(tts.texts, [])
        self.assertIn("DP_C2C_CONFIRM=,", origs[1]["Variable"])
        self.assertIn("DP_C2C_ANN=,", origs[1]["Variable"])

    def test_validation(self):
        base = {"id": 1, "desk_ext": "109", "number": "09990012345"}
        self.assertIsNone(validate({**base, "targets": [{"dial": "PJSIP/1,,9"}]})[0])
        self.assertIsNone(validate({**base, "targets": [{"dial": "PJSIP/1"}] * 5})[0])
        self.assertIsNone(validate({**base, "targets": "PJSIP/1"})[0])
        job, _ = validate({**base, "targets": [{"dial": "PJSIP/1", "timeout": 999}],
                           "announce": "Lead: Acme & Sons (Springfield)\n<x> ₹500"})
        self.assertEqual(job["targets"][0]["timeout"], 60)
        self.assertEqual(job["targets"][0]["kind"], "device")
        self.assertEqual(job["announce"], "Lead Acme & Sons Springfield x 500")
        self.assertEqual(job["device"], "PJSIP/1")


class TestDid(unittest.TestCase):
    BASE = {"id": 9, "desk_ext": "109", "number": "09990012345", "device": "Local/99188@ring-device/n"}

    def test_did_formats(self):
        job, _ = validate({**self.BASE, "did": "+919876520024"})
        self.assertEqual(job["did"], "919876520024")
        job, _ = validate({**self.BASE, "did": "+919876520024"}, "e164")
        self.assertEqual(job["did"], "+919876520024")
        job, _ = validate(self.BASE)
        self.assertEqual(job["did"], "")

    def test_bad_did(self):
        for bad in ("12345", "+91 79 4000", "9876520024;x", "1" * 16):
            job, err = validate({**self.BASE, "did": bad})
            self.assertIsNone(job, bad)
            self.assertEqual(err, "bad did")


class TestDidLegs(TestTargets):
    def test_did_on_every_leg(self):
        _, origs, _, _ = self._run(["0", "4"], [["CONNECTING", "ANSWER"]], extra={"did": "+919876520024"})
        self.assertEqual(len(origs), 2)
        for o in origs:
            self.assertIn("DP_C2C_DID=919876520024", o["Variable"])

    def test_no_did_empty_variable(self):
        _, origs, _, _ = self._run(["4"], [["CONNECTING", "ANSWER"]])
        self.assertIn("DP_C2C_DID=", origs[0]["Variable"])
        self.assertNotIn("DP_C2C_DID=9", origs[0]["Variable"])


class TestTts(unittest.TestCase):
    def test_render_and_cache(self):
        tmp = tempfile.mkdtemp()
        calls = []

        def fake_run(args, **kw):
            calls.append(args[0])
            out = args[-1] if args[0].endswith("sox") else args[args.index("-o") + 1]
            with open(out, "wb") as f:
                f.write(b"RIFF")

        from unittest import mock

        from pbx_connector.c2c import Tts
        cfg = make_cfg(c2c_tts_dir=os.path.join(tmp, "tts"), c2c_flite="/x/flite", c2c_sox="/x/sox")
        with mock.patch("pbx_connector.c2c.subprocess.run", fake_run):
            name = Tts(cfg).sound("Hello  there")
            again = Tts(cfg).sound("Hello there")
        self.assertTrue(name.startswith("tts/"))
        self.assertEqual(name, again)
        self.assertEqual(calls, ["/x/flite", "/x/sox"])  # second call came from the cache
        self.assertTrue(os.path.exists(os.path.join(tmp, name + ".wav")))

    def test_failure_means_no_announcement(self):
        from pbx_connector.c2c import Tts
        cfg = make_cfg(c2c_tts_dir=tempfile.mkdtemp(), c2c_flite="/nonexistent/flite")
        self.assertEqual(Tts(cfg).sound("Hello"), "")


class TestActionIds(unittest.TestCase):
    def test_sessions_do_not_share_action_ids(self):
        # 05-11: two auto-calls at once both waited for "pbx-2"; one took the
        # other's OriginateResponse ("answered" on a mobile that never answered)
        from pbx_connector.ami import AMI
        a, b = AMI("h", 1, "u", "s"), AMI("h", 1, "u", "s")
        self.assertNotEqual(a._tag, b._tag)
