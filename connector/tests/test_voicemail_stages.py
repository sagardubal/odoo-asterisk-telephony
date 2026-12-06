"""Round 8: staged ringing variables and voicemail messages
as recordings."""

import os
import tempfile
import time
import unittest

from pbx_connector import agi, voicemail
from pbx_connector.cdr import CdrAggregator
from pbx_connector.recordings import resolve, sign

from . import fixtures as F
from .helpers import FakeAGIChannel, FakeOdoo, make_cfg, write_file


class TestStagedAgi(unittest.TestCase):
    def setUp(self):
        self.odoo = FakeOdoo()
        self.cfg = make_cfg(base_url=self.odoo.url)

    def tearDown(self):
        self.odoo.close()

    def _run(self):
        ch = FakeAGIChannel({"agi_arg_1": "9000012345", "agi_arg_2": "919876520001"})
        agi.route(agi.AGI(ch.stdin, ch.stdout), self.cfg)
        return ch.variables()

    def test_asks_for_stages(self):
        self.odoo.default = (200, {"target_type": "team", "extension": "401",
                                   "reason": "did_shared"}, 0)
        self._run()
        self.assertIn("stages=2", self.odoo.requests[0]["path"])

    def test_new_odoo_staged_user(self):
        self.odoo.default = (200, {
            "target_type": "user", "extension": "139", "fallback_queue": "401",
            "ring_seconds": 20, "ring_targets": "Local/99136@ring-device/n",
            "ring_seconds1": 10,
            "ring_targets2": "Local/139@ring-device/n&Local/339@from-internal/n",
            "ring_seconds2": 15, "owner_user_id": 7, "reason": "affinity"}, 0)
        v = self._run()
        self.assertEqual(v["DP_TARGETS"], "Local/99136@ring-device/n")
        self.assertEqual(v["DP_RING1"], "10")
        self.assertEqual(v["DP_TARGETS2"],
                         "Local/139@ring-device/n&Local/339@from-internal/n")
        self.assertEqual(v["DP_RING2"], "15")
        self.assertEqual(v["DP_RING"], "20")  # old variable kept

    def test_new_odoo_staged_team(self):
        self.odoo.default = (200, {
            "target_type": "team", "extension": "401", "fallback_queue": "401",
            "ring_seconds": 20, "ring_targets": "Local/119@ring-device/n&"
            "Local/99136@ring-device/n", "ring_seconds1": 10,
            "ring_targets2": "Local/339@from-internal/n", "ring_seconds2": 15,
            "team_id": 1, "reason": "did_shared"}, 0)
        v = self._run()
        self.assertEqual((v["DP_TARGET_TYPE"], v["DP_EXTENSION"]), ("team", "401"))
        self.assertEqual(v["DP_TARGETS"].count("&"), 1)
        self.assertEqual((v["DP_RING1"], v["DP_TARGETS2"], v["DP_RING2"]),
                         ("10", "Local/339@from-internal/n", "15"))

    def test_old_odoo_behaves_as_before(self):
        # no ring_targets2 / ring_seconds1/2: one stage for ring_seconds
        self.odoo.default = (200, {
            "target_type": "user", "extension": "139", "fallback_queue": "401",
            "ring_seconds": 20, "ring_targets": "Local/139@ring-device/n&"
            "Local/339@from-internal/n", "reason": "affinity"}, 0)
        v = self._run()
        self.assertEqual((v["DP_RING"], v["DP_RING1"]), ("20", "20"))
        self.assertEqual((v["DP_TARGETS2"], v["DP_RING2"]), ("", "0"))
        self.odoo.default = (200, {"target_type": "team", "extension": "401",
                                   "fallback_queue": "401", "ring_targets": "",
                                   "reason": "did_shared"}, 0)
        v = self._run()
        self.assertEqual((v["DP_TARGETS"], v["DP_TARGETS2"]), ("", ""))

    def test_unsafe_or_odd_stage_values(self):
        self.odoo.default = (200, {
            "target_type": "user", "extension": "139", "ring_seconds": 20,
            "ring_targets": "Local/99136@ring-device/n", "ring_seconds1": "x",
            "ring_targets2": "PJSIP/139,,,30)&System(rm)", "ring_seconds2": 999,
            "reason": "affinity"}, 0)
        v = self._run()
        self.assertEqual(v["DP_RING1"], "20")  # bad value -> owner ring time
        self.assertEqual((v["DP_TARGETS2"], v["DP_RING2"]), ("", "0"))
        # stage 2 without stage 1 is dropped (Follow Me rings everything)
        self.odoo.default = (200, {
            "target_type": "user", "extension": "139", "ring_targets": "",
            "ring_targets2": "Local/339@from-internal/n", "ring_seconds2": 15,
            "reason": "affinity"}, 0)
        v = self._run()
        self.assertEqual((v["DP_TARGETS"], v["DP_TARGETS2"], v["DP_RING2"]), ("", "", "0"))

    def test_failure_still_default_queue(self):
        self.odoo.default = (500, {}, 0)
        v = self._run()
        self.assertEqual((v["DP_TARGET_TYPE"], v["DP_EXTENSION"]), ("team", "400"))
        self.assertEqual((v["DP_TARGETS"], v["DP_TARGETS2"], v["DP_RING2"]), ("", "", "0"))
        self.assertEqual(v["DP_VM_BOX"], "490")


TXT = """;
; Message Information file
;
[message]
origmailbox=490
context=vm-fallback
exten=s
priority=8
callerchan={chan}
callerid={cid}
origtime={t}
{msg_id}flag=
duration=13
"""


class VoicemailBase(unittest.TestCase):
    def setUp(self):
        self.vm = tempfile.mkdtemp(prefix="pbx-vm-")
        self.cfg = make_cfg(voicemail_dir=self.vm, voicemail_box="490",
                            rec_secret="rs", rec_allowed_ips=["127.0.0.1"],
                            monitor_dir=tempfile.mkdtemp(prefix="pbx-mon-"))

    def msg(self, folder, n, chan="PJSIP/Plivo-00000010", cid="9991122233", t=0,
            msg_id="", box="490", audio=b"RIFFvm"):
        stem = os.path.join(self.vm, "default", box, folder, f"msg{n:04d}")
        write_file(stem + ".txt", TXT.format(
            chan=chan, cid=cid, t=t, msg_id=f"msg_id={msg_id}\n" if msg_id else "").encode())
        if audio is not None:
            write_file(stem + ".wav", audio)
        return stem


class TestVoicemailMatching(VoicemailBase):
    def setUp(self):
        super().setUp()
        self.agg = CdrAggregator(self.cfg)
        # IST 19:30:20 = epoch of the VoiceMail leg in F.INBOUND_VOICEMAIL
        self.t = self.agg.to_epoch("2026-09-21 19:30:20")

    def rows(self, userfield="", lastdata="490@default,s"):
        rows = [dict(r) for r in F.INBOUND_VOICEMAIL]
        rows[1]["lastdata"] = lastdata
        rows[1]["userfield"] = userfield
        return rows

    def test_tag_from_hangup_handler(self):
        stem = self.msg("INBOX", 0, t=self.t + 1, msg_id="1790662627-00000000")
        p = self.agg.aggregate(self.rows(userfield="VM:" + stem))
        self.assertEqual(p["disposition"], "voicemail")
        self.assertEqual(p["recording"], "voicemail/default/490/1790662627-00000000")
        self.assertEqual(p["voicemail"], p["recording"])
        self.assertNotIn("VM:", p["tags"])  # not a PBX tag for Odoo

    def test_txt_match_without_tag(self):
        # another caller at the same time, and the right one already moved to Old
        self.msg("INBOX", 0, chan="PJSIP/Plivo-00000099", cid="9000000000", t=self.t,
                 msg_id="other")
        self.msg("Old", 3, t=self.t + 2, msg_id="mine")
        p = self.agg.aggregate(self.rows())
        self.assertEqual(p["recording"], "voicemail/default/490/mine")

    def test_txt_without_msg_id_uses_path(self):
        self.msg("INBOX", 1, t=self.t + 2)
        p = self.agg.aggregate(self.rows())
        self.assertEqual(p["recording"], "voicemail/default/490/INBOX/msg0001.wav")

    def test_no_match(self):
        self.msg("INBOX", 0, t=self.t - 3600, msg_id="old")  # an hour earlier
        p = self.agg.aggregate(self.rows())
        self.assertEqual((p["disposition"], p["recording"]), ("voicemail", ""))
        self.assertNotIn("voicemail", p)

    def test_box_not_allowed(self):
        self.msg("INBOX", 0, t=self.t, msg_id="x", box="500")
        p = self.agg.aggregate(self.rows(lastdata="500@default,s"))
        self.assertEqual(p["recording"], "")
        self.cfg.voicemail_boxes = ["490", "500"]
        p = self.agg.aggregate(self.rows(lastdata="500@default,s"))
        self.assertEqual(p["recording"], "voicemail/default/500/x")

    def test_tag_outside_spool_ignored(self):
        outside = tempfile.mkdtemp(prefix="pbx-evil-")
        write_file(os.path.join(outside, "msg0000.txt"), b"msg_id=evil\n")
        p = self.agg.aggregate(self.rows(userfield="VM:" + outside + "/msg0000"))
        self.assertEqual(p["recording"], "")

    def test_answered_call_keeps_its_recording(self):
        self.msg("INBOX", 0, t=self.t, msg_id="x")
        p = self.agg.aggregate(F.INBOUND_ANSWERED)
        self.assertTrue(p["recording"].startswith("2026/09/21/"))


class TestVoicemailServing(VoicemailBase):
    def _resolve(self, rel, ip="127.0.0.1"):
        exp = int(time.time()) + 60
        return resolve(self.cfg, rel, exp, sign("rs", rel, exp), ip)

    def test_serves_by_msg_id_and_path(self):
        stem = self.msg("Old", 2, msg_id="1790662627-00000000")
        self.assertEqual(self._resolve("voicemail/default/490/1790662627-00000000"),
                         (200, os.path.realpath(stem + ".wav")))
        self.assertEqual(self._resolve("voicemail/default/490/Old/msg0002.wav"),
                         (200, os.path.realpath(stem + ".wav")))

    def test_refusals(self):
        self.msg("INBOX", 0, msg_id="ok")
        self.msg("INBOX", 0, msg_id="b500", box="500")
        write_file(os.path.join(self.vm, "default", "490", "INBOX", "greet.wav"), b"x")
        cases = [
            "voicemail/default/500/b500",                 # box not allowed
            "voicemail/default/490/nope",                 # unknown msg_id
            "voicemail/default/490/INBOX/greet.wav",      # not a message file
            "voicemail/default/490/../500/INBOX/msg0000.wav",
            "voicemail/default/490/INBOX/../../500/INBOX/msg0000.wav",
            "voicemail/../../etc/passwd",
            "voicemail/default/490",
        ]
        for rel in cases:
            self.assertEqual(self._resolve(rel)[0], 404, rel)
        # signature and IP checks still come first
        exp = int(time.time()) + 60
        rel = "voicemail/default/490/ok"
        self.assertEqual(resolve(self.cfg, rel, exp, "0" * 64, "127.0.0.1")[0], 403)
        self.assertEqual(self._resolve(rel, ip="10.1.1.1")[0], 403)
        self.assertEqual(self._resolve(rel)[0], 200)

    def test_allowed_boxes(self):
        self.assertEqual(voicemail.allowed_boxes(self.cfg), {("default", "490")})
        self.cfg.voicemail_box = "off"
        self.assertEqual(voicemail.allowed_boxes(self.cfg), {("default", "490")})
        self.cfg.voicemail_boxes = ["491@sales", "../x"]
        self.assertEqual(voicemail.allowed_boxes(self.cfg), {("sales", "491")})


if __name__ == "__main__":
    unittest.main()
