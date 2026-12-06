# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import unittest

from pbx_connector import pbxwatch

CONTACTS = """
  Contact:  <Aor/ContactUri............................> <Hash....> <Status> <RTT(ms)..>
==========================================================================================
  Contact:  100/sip:100@10.0.8.3:56846;transport=TLS   563f7d4307 Avail        17.7
  Contact:  106/sip:106@10.0.8.4:34502;transport=TLS   563f7d4308 Avail        55.1
  Contact:  128/sip:128@10.0.8.5:24465;x-ast-orig-host= 63c829535b Unavail         nan
  Contact:  99211/sip:x@10.0.8.6:61608;transport=ws   1111111111 Avail        2.0
  Contact:  Plivo/sip:sip.carrier.example:5060               9a8b7c6d5e Avail        30.0
"""
REGS = """
 <Registration/ServerURI..............................>  <Auth....................>  <Status.......>
 gsm-gateway-reg/sip:192.0.2.115                          gsm-gateway-auth             Rejected
"""


def settings(**kw):
    s = {"trunks": ["Plivo"], "registrations": [], "min_phones": 2, "disk_min_free_pct": 10,
         "fail_after": 2, "repeat_minutes": 60, "heartbeat_minutes": 2}
    s.update(kw)
    return s


class TestPbxWatch(unittest.TestCase):
    def test_parse_real_output(self):
        c = pbxwatch.parse_contacts(CONTACTS)
        self.assertEqual(c["128"], ["Unavail"])
        self.assertEqual(c["Plivo"], ["Avail"])
        self.assertNotIn("<Aor", c)
        self.assertEqual(pbxwatch.parse_registrations(REGS), {"gsm-gateway-reg": "Rejected"})

    def test_healthy(self):
        res = pbxwatch.evaluate(CONTACTS, REGS, settings(), True, 55.0, True)
        self.assertTrue(all(ok for ok, _ in res.values()), res)
        self.assertEqual(res["phones"], (True, "2 online"))  # 100 + 106, not 128, not the trunk

    def test_problems_detected(self):
        down = CONTACTS.replace("9a8b7c6d5e Avail", "9a8b7c6d5e Unavail")
        res = pbxwatch.evaluate(down, REGS, settings(min_phones=5, registrations=["gsm-gateway-reg"]),
                                False, 4.0, False)
        bad = {k for k, (ok, _) in res.items() if not ok}
        self.assertEqual(bad, {"trunk:Plivo", "reg:gsm-gateway-reg", "phones", "connector", "disk", "odoo"})
        # asterisk dead: one alert, nothing else judged
        self.assertEqual(pbxwatch.evaluate(None, "", settings(), True, 50, True),
                         {"asterisk": (False, "no answer")})

    def test_alert_after_two_runs_repeat_hourly_then_recover(self):
        s, state = settings(), {}
        down = {"asterisk": (False, "no answer")}
        self.assertEqual(pbxwatch.decide(state, down, s, 1000), [])          # one blip: quiet
        self.assertEqual(pbxwatch.decide(state, down, s, 1060),
                         [("asterisk", "problem", "no answer")])
        self.assertEqual(pbxwatch.decide(state, down, s, 1120), [])          # no spam
        self.assertEqual(pbxwatch.decide(state, down, s, 1060 + 3600),
                         [("asterisk", "still", "no answer")])
        self.assertEqual(pbxwatch.decide(state, {"asterisk": (True, "")}, s, 9000),
                         [("asterisk", "recovered", "")])
        self.assertEqual(pbxwatch.decide(state, {"asterisk": (True, "")}, s, 9060), [])

    def test_trunk_calls_refused_like_31_oct(self):
        s = settings(call_window_minutes=15, call_min_refused=5)
        # outage window 17:05-17:35: 17 of 18 ended unanswered within 3 s
        outage = [("NO ANSWER", 1)] * 6 + [("NO ANSWER", 9)]
        ok, detail = pbxwatch.trunk_calls(outage, s)
        self.assertFalse(ok)
        self.assertEqual(detail, "6 of 7 calls refused in 15 min, 0 answered")
        # a normal busy hour: many ring out, some answered -> fine
        normal = [("ANSWERED", 60)] * 10 + [("NO ANSWER", 30)] * 8 + [("NO ANSWER", 2)] * 2
        self.assertTrue(pbxwatch.trunk_calls(normal, s)[0])
        # one answered call clears it at once
        self.assertTrue(pbxwatch.trunk_calls(outage + [("ANSWERED", 20)], s)[0])
        # nobody dialling: no judgement (no false 'recovered')
        self.assertIsNone(pbxwatch.trunk_calls([], s)[0])
        self.assertIsNone(pbxwatch.trunk_calls([("NO ANSWER", 1)] * 3, s)[0])
        # enough calls, all ringing out normally (lunch time): fine
        self.assertTrue(pbxwatch.trunk_calls([("NO ANSWER", 25)] * 6, s)[0])

    def test_unjudged_check_keeps_state(self):
        s, state = settings(), {}
        bad = {"calls:Plivo": (False, "6 of 7")}
        pbxwatch.decide(state, bad, s, 0)
        self.assertEqual(pbxwatch.decide(state, bad, s, 60), [("calls:Plivo", "problem", "6 of 7")])
        self.assertEqual(pbxwatch.decide(state, {"calls:Plivo": (None, "0 of 0")}, s, 120), [])
        self.assertTrue(state["calls:Plivo"]["alerted"])

    def test_public_ip(self):
        self.assertEqual(pbxwatch.public_ip_check("203.0.113.10", "203.0.113.10"),
                         {"internet": (True, "203.0.113.10"), "public_ip": (True, "main line 203.0.113.10")})
        res = pbxwatch.public_ip_check("203.0.113.99", "203.0.113.10")
        self.assertFalse(res["public_ip"][0])
        self.assertIn("203.0.113.99", res["public_ip"][1])
        self.assertEqual(pbxwatch.public_ip_check(None, "203.0.113.10"),
                         {"internet": (False, "no public IP service answers")})
        self.assertIsNone(pbxwatch.public_ip_check("1.2.3.4", None)["public_ip"][0])
        self.assertEqual(pbxwatch.parse_announced(
            " external_media_address      : 203.0.113.10\n external_signaling_address  : 203.0.113.10\n"),
            "203.0.113.10")
        self.assertIsNone(pbxwatch.parse_announced("nothing"))

    def test_switch_only_when_enabled_stable_and_not_too_often(self):
        s = settings(external_ip_action="switch")
        self.assertFalse(pbxwatch.should_switch({"fails": 2}, "203.0.113.99", s, 10000))
        self.assertTrue(pbxwatch.should_switch({"fails": 3}, "203.0.113.99", s, 10000))
        self.assertFalse(pbxwatch.should_switch({"fails": 9, "switched": 9000}, "203.0.113.99", s, 10000))
        self.assertFalse(pbxwatch.should_switch({"fails": 9}, "203.0.113.99; rm", s, 10000))
        self.assertFalse(pbxwatch.should_switch({"fails": 9}, "203.0.113.99",
                                                settings(external_ip_action="alert"), 10000))

    def test_backup_age(self):
        s = settings(backup_max_age_hours=36)
        self.assertEqual(pbxwatch.backup_check(None, s), {"backup": (False, "no off-site backup yet")})
        self.assertTrue(pbxwatch.backup_check(20, s)["backup"][0])
        self.assertFalse(pbxwatch.backup_check(40, s)["backup"][0])
        self.assertEqual(pbxwatch.backup_check(None, settings(backup_max_age_hours=0)), {})

    def test_settings_defaults_and_inline_comments(self):
        import os
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
            fh.write("[pbxwatch]\nenabled = yes\nexternal_ip_action = switch ; careful\n"
                     "backup_max_age_hours = 36 ; hours\n")
        try:
            s = pbxwatch.settings(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertEqual((s["external_ip_action"], s["backup_max_age_hours"]), ("switch", 36.0))
        self.assertEqual((s["call_window_minutes"], s["call_min_refused"]), (15, 5))
        self.assertEqual(s["public_ip_urls"], ["https://api.ipify.org", "https://ifconfig.me/ip"])

    def test_messages(self):
        self.assertIn("PROBLEM - phone system: Outgoing calls on Plivo: 6 of 7",
                      pbxwatch.message("calls:Plivo", "problem", "6 of 7", 0, 0))
        self.assertIn("now announces 203.0.113.99", pbxwatch.message("public_ip", "switched", "203.0.113.99", 0, 0))
        self.assertIn("PROBLEM - phone system: Trunk Plivo: no contact since",
                      pbxwatch.message("trunk:Plivo", "problem", "no contact", 0, 0))
        self.assertEqual(pbxwatch.message("disk", "recovered", "40% free", 0, 0),
                         "RECOVERED - phone system: PBX disk OK again (40% free).")


if __name__ == "__main__":
    unittest.main()
