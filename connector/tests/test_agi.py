import time
import unittest

from pbx_connector import agi
from pbx_connector.extmap import desk_extension, format_cid

from .helpers import FakeAGIChannel, FakeOdoo, make_cfg


class TestExtMap(unittest.TestCase):
    def test_desk_extension(self):
        cfg = make_cfg()
        self.assertEqual(desk_extension("99101", cfg), "101")
        self.assertEqual(desk_extension("991012", cfg), "101")
        self.assertEqual(desk_extension("301", cfg), "101")
        self.assertEqual(desk_extension("141", cfg), "141")
        self.assertEqual(desk_extension("", cfg), "")

    def test_format_cid(self):
        self.assertEqual(format_cid("+919876520001", "e164_noplus"), "919876520001")
        self.assertEqual(format_cid("+919876520001", "e164"), "+919876520001")
        self.assertEqual(format_cid("+919876520001", "national", "91"), "09876520001")
        self.assertEqual(format_cid("+919876520001", "national"), "0919876520001")
        self.assertEqual(format_cid("", "e164"), "")

    def test_dial_digits(self):
        from pbx_connector.extmap import dial_digits
        self.assertEqual(dial_digits("+919876520011", "91"), "09876520011")
        self.assertEqual(dial_digits("+14155550100", "91"), "0014155550100")
        self.assertEqual(dial_digits("+919876520011", ""), "00919876520011")
        self.assertEqual(dial_digits("", "91"), "")


class TestAgiRoute(unittest.TestCase):
    def setUp(self):
        self.odoo = FakeOdoo()
        self.cfg = make_cfg(base_url=self.odoo.url)

    def tearDown(self):
        self.odoo.close()

    def _run(self, handler=agi.route, args=("+919000012345", "+919876520001")):
        ch = FakeAGIChannel({"agi_request": "pbx-route.agi",
                             **{f"agi_arg_{i + 1}": a for i, a in enumerate(args)}})
        handler(agi.AGI(ch.stdin, ch.stdout), self.cfg)
        return ch.variables()

    def test_owner_with_forward(self):
        self.cfg.default_country_code = "91"
        self.odoo.default = (200, {
            "target_type": "user", "extension": "101", "fallback_queue": "410",
            "forward_mobile": "+919876520011", "ring_seconds": 20,
            "owner_user_id": 7, "owner_name": "Wēs Sample!", "reason": "affinity"}, 0)
        v = self._run()
        self.assertEqual(v["DP_TARGET_TYPE"], "user")
        self.assertEqual(v["DP_EXTENSION"], "101")
        self.assertEqual(v["DP_QUEUE"], "410")
        self.assertEqual(v["DP_FORWARD"], "09876520011")
        self.assertEqual(v["DP_RING"], "20")
        self.assertEqual(v["DP_OWNER_NAME"], "Wes Sample")
        req = self.odoo.requests[0]
        self.assertTrue(req["path"].startswith("/pbx_telephony/route?caller=%2B919000012345&did="))
        self.assertEqual(req["token"], "tok")

    def test_team(self):
        self.odoo.default = (200, {"target_type": "team", "extension": "410",
                                   "fallback_queue": "410", "reason": "did_shared"}, 0)
        v = self._run()
        self.assertEqual((v["DP_TARGET_TYPE"], v["DP_EXTENSION"], v["DP_FORWARD"]),
                         ("team", "410", ""))

    def test_fallbacks(self):
        cases = [
            (500, {"error": "x"}, 0),                  # server error
            (403, {"error": "forbidden"}, 0),          # wrong token
            (200, {"target_type": "nonsense"}, 0),     # garbage
            (200, {"target_type": "user", "extension": ""}, 0),  # no extension
            (200, {"target_type": "user", "extension": "101"}, 2.0),  # too slow
        ]
        for resp in cases:
            self.odoo.responses = [resp]
            t = time.monotonic()
            v = self._run()
            took = time.monotonic() - t
            self.assertEqual(v["DP_TARGET_TYPE"], "team", resp)
            self.assertEqual(v["DP_EXTENSION"], "400", resp)
            self.assertEqual(v["DP_ROUTE_REASON"], "connector_error", resp)
            self.assertLess(took, 1.5, resp)

    def test_after_hours_voice_file(self):
        import os
        import tempfile
        snd = tempfile.mkdtemp()
        self.cfg.c2c_tts_dir = os.path.join(snd, "tts")
        os.makedirs(self.cfg.c2c_tts_dir)
        open(os.path.join(self.cfg.c2c_tts_dir, "0123456789abcdef.wav"), "wb").close()
        for sound, expect in (("tts/0123456789abcdef", "tts/0123456789abcdef"),
                              ("tts/fedcba9876543210", ""),   # not on disk
                              ("../../etc/passwd", "")):            # not ours
            self.odoo.default = (200, {"target_type": "voicemail", "vm_sound": sound,
                                       "reason": "after_hours"}, 0)
            v = self._run()
            self.assertEqual((v["DP_TARGET_TYPE"], v.get("DP_VM_MSG", "")), ("voicemail", expect), sound)

    def test_odoo_down(self):
        self.cfg.base_url = "http://127.0.0.1:9"  # nothing listens
        v = self._run()
        self.assertEqual((v["DP_TARGET_TYPE"], v["DP_EXTENSION"]), ("team", "400"))

    def test_outbound_cid(self):
        self.odoo.default = (200, {"caller_id": "+919876520001", "reason": "next_call"}, 0)
        v = self._run(agi.outbound_cid, ("991012",))
        self.assertEqual(v["DP_CID"], "919876520001")
        self.assertIn("extension=101", self.odoo.requests[0]["path"])
        self.odoo.default = (500, {}, 0)
        v = self._run(agi.outbound_cid, ("301",))
        self.assertEqual(v["DP_CID"], "")
        self.assertIn("extension=101", self.odoo.requests[1]["path"])


class TestSetVarQuoting(unittest.TestCase):
    def test_escapes(self):
        ch = FakeAGIChannel({})
        a = agi.AGI(ch.stdin, ch.stdout)
        a.set_var("MESSAGE(body)", 'say "hi"\\now\nline2')
        self.assertEqual(ch.stdout.getvalue().strip(),
                         'SET VARIABLE MESSAGE(body) "say \\"hi\\"\\\\now / line2"')


class TestRound6Agi(unittest.TestCase):
    def setUp(self):
        self.odoo = FakeOdoo()
        self.cfg = make_cfg(base_url=self.odoo.url)

    def tearDown(self):
        self.odoo.close()

    def _run(self, handler, args):
        ch = FakeAGIChannel({f"agi_arg_{i + 1}": a for i, a in enumerate(args)})
        handler(agi.AGI(ch.stdin, ch.stdout), self.cfg)
        return ch.variables()

    def test_ring_targets(self):
        self.odoo.default = (200, {
            "target_type": "user", "extension": "", "fallback_queue": "410",
            "ring_targets": "Local/119@ring-device/n", "ring_seconds": 20,
            "owner_user_id": 9, "reason": "affinity"}, 0)
        v = self._run(agi.route, ("9000012345", ""))
        self.assertEqual((v["DP_TARGET_TYPE"], v["DP_TARGETS"]),
                         ("user", "Local/119@ring-device/n"))
        # anything that is not a plain dial target is dropped (Follow Me then)
        self.odoo.default = (200, {
            "target_type": "user", "extension": "139",
            "ring_targets": "PJSIP/139,,,30)&System(rm)", "reason": "affinity"}, 0)
        v = self._run(agi.route, ("9000012345", ""))
        self.assertEqual((v["DP_TARGETS"], v["DP_EXTENSION"]), ("", "139"))

    def test_extension_and_queue_must_be_digits(self):
        self.odoo.default = (200, {
            "target_type": "user", "extension": "1@from-internal/n&Local/9",
            "fallback_queue": "41;0", "reason": "affinity"}, 0)
        v = self._run(agi.route, ("9000012345", ""))
        # no usable extension -> the default-queue fallback, never the injected text
        self.assertEqual((v["DP_EXTENSION"], v["DP_QUEUE"]), ("400", "400"))
        self.assertEqual(v["DP_ROUTE_REASON"], "connector_error")
        # devices listed by Odoo keep working; the bad extension is blanked, bad queue replaced
        self.odoo.default = (200, {
            "target_type": "user", "extension": "1;x", "fallback_queue": "41 0",
            "ring_targets": "Local/119@ring-device/n", "reason": "affinity"}, 0)
        v = self._run(agi.route, ("9000012345", ""))
        self.assertEqual((v["DP_EXTENSION"], v["DP_QUEUE"], v["DP_TARGETS"]),
                         ("", "400", "Local/119@ring-device/n"))

    def test_outcid_sends_raw_endpoint(self):
        self.odoo.default = (200, {"caller_id": "+919876520026"}, 0)
        self._run(agi.outbound_cid, ("991362",))
        self.assertIn("extension=136", self.odoo.requests[0]["path"])
        self.assertIn("endpoint=991362", self.odoo.requests[0]["path"])
